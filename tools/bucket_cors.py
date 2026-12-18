"""The bucket's CORS rule — what a browser needs to upload and read an attachment directly (§4.3).

```
uv run --env-file <file> python -m tools.bucket_cors --environment production
uv run --env-file <file> python -m tools.bucket_cors --environment production --check
```

**Why the bucket needs one at all.** An upload never crosses the API: `POST /v1/attachments`
returns a presigned `PUT` and the web client sends the bytes straight to the bucket
(`chat/attachment_router.py`, `data/objects.py` `presigned_write_url`), and a ready attachment is
read the same way, through a presigned `GET` the client fetches. The bucket is on another origin
than the web client, so the browser asks the bucket — not the API — whether that origin may make
the request. With no rule the answer is no, and every upload from the web client fails before a
byte is sent. The API's own CORS settings (`CORS_ALLOWED_ORIGINS`) govern the API and nothing
else.

**What the rule allows, and why each part is exactly that** (founder decision, 2026-12-06: `PUT`
and `GET` from Eulen's web origins, on the attachment bucket only):

- *Methods `PUT` and `GET`.* The two requests a browser makes: the upload and the read. No
  `HEAD`, `POST` or `DELETE` — the client makes none, and a presigned URL is signed for one method,
  so allowing another would admit nothing a signature does not already refuse.
- *Request header `content-type` and nothing else.* A browser's preflight lists in
  `Access-Control-Request-Headers` only the headers that are not CORS-safelisted, lowercased
  (Fetch, "CORS-unsafe request-header names"). The presigned `PUT` carries two signed headers:
  `Content-Type`, which is CORS-unsafe for every type but `text/plain` and so is asked for, and
  `Content-Length`, which is a forbidden request-header the browser sets itself from the body and
  which never appears in a preflight. A rule naming `content-length` would allow nothing.
- *No exposed headers.* The client reads the status and the body; it reads no `ETag` and no
  `x-amz-*` header, because the ingestion job — not the client — confirms what landed.
- *A preflight is cached for `MAX_AGE_SECONDS`.* A browser caches a preflight per URL, and every
  presigned URL is unique and expires after `OBJECT_STORAGE_PRESIGNED_TTL_SECONDS` (300). An
  entry that outlived its URL could never be used, so the cache is no longer than the URL.

**The bucket holds every prefix, so the rule covers every prefix.** Eulen has one private bucket
(`OBJECT_STORAGE_BUCKET`), and an S3 CORS rule belongs to a bucket, not a prefix. That widens
nothing that matters: CORS decides only whether a page on an allowed origin may read a response,
and every object is reachable only through a presigned URL the API issues after its ownership
check. The rule grants no access; the signature does.

**This command needs a credential the backend does not run with.** The backend's own token is
scoped to reading and writing objects and cannot reconfigure the bucket (`data/objects.py`), so
`GetBucketCors` and `PutBucketCors` are refused with it. Run this with a bucket-administration
token supplied as `OBJECT_STORAGE_ACCESS_KEY_ID` and `OBJECT_STORAGE_SECRET_ACCESS_KEY` for this
command only, and never set that token on a service (`OPERATIONS.md`, "The attachment bucket's
CORS rule").

**Applying is idempotent.** The bucket's current rule is read first; a bucket already holding
exactly this rule is left alone, and one holding anything else — or nothing — is given this rule,
which replaces the whole configuration (`PutBucketCors` has no merge), and is read back to confirm
it. The report is JSON on stdout. Exit codes follow the other reconciliations: `0` when the bucket
holds the rule (already, or now), `1` under `--check` when it does not, and `2` for "not
measured" — storage not configured, or the credential refused — so a command that never reached
the bucket is never mistaken for one that found it right.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import BotoCoreError, ClientError

from config import Environment, load_settings
from eulen.data.objects import ObjectStorage, ObjectStorageNotConfiguredError

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client
    from mypy_boto3_s3.type_defs import CORSRuleTypeDef

EXIT_OK: Final = 0
EXIT_DIFFERS: Final = 1
EXIT_UNMEASURED: Final = 2


class Deployment(StrEnum):
    """Where a bucket serves: the two hosted environments, and a developer's or test stack's."""

    PRODUCTION = "production"
    STAGING = "staging"
    LOCAL = "local"


PREVIEW_ORIGIN: Final = "https://web-eulen-frontend-pr-*.up.railway.app"
"""Every pull-request preview of the web app (`eulen-frontend`'s `web` service), which runs against
staging. The marketing site's previews (`site-…`) are not admitted: the site never touches storage.

**Wider than the API's pattern, because the bucket cannot be told what the API is.** The API
matches previews with `^https://(web|site)-eulen-frontend-pr-[1-9][0-9]{0,3}\\.up\\.railway\\.app$`
(`OPERATIONS.md`, "Browser origins"). A bucket's `AllowedOrigins` takes no regular expression:
Cloudflare R2 accepts at most one `*` per origin, which may span dots, and S3 the same single `*`.
This is the narrowest pattern that admits the preview hostnames — fixed scheme, fixed service and
repository prefix, fixed `.up.railway.app` suffix — and it also admits any other hostname of that
shape (`…-pr-x.up.railway.app`, `…-pr-1.x.up.railway.app`), each of which is a Railway-issued name
another Railway user could claim. The cost is bounded by what CORS decides: such a page could read
a response only with a presigned URL, which only the API issues, after a staging sign-in.
"""

ORIGINS: Final[Mapping[Deployment, tuple[str, ...]]] = {
    Deployment.PRODUCTION: ("https://app.eulen.ai",),
    Deployment.STAGING: ("https://app.eulen.ai", "https://app-staging.eulen.ai", PREVIEW_ORIGIN),
    Deployment.LOCAL: (
        "http://localhost:5173",
        "http://localhost:8080",
        "http://127.0.0.1:4180",
    ),
}
"""The web app's origins per deployment — the app's share of what the API's `CORS_ALLOWED_ORIGINS`
admits there (`OPERATIONS.md`, "Browser origins"). The API also admits the marketing site, which
reads `GET /v1/plans` and never touches storage, so the bucket does not. Staging admits the
production app beside its own, as the API's staging list does.

`LOCAL` is the client's development server (`5173`), its production image served locally
(`8080`), and the end-to-end suite's page (`127.0.0.1:4180`); a port cannot be a wildcard, so each
is named. A development or test bucket takes `LOCAL`, and never a hosted one's origins: a bucket
holding real students' files admits only the origins that serve them."""

METHODS: Final[tuple[str, ...]] = ("PUT", "GET")
REQUEST_HEADERS: Final[tuple[str, ...]] = ("content-type",)
MAX_AGE_SECONDS: Final = 300


def rule(deployment: Deployment) -> CORSRuleTypeDef:
    """The one CORS rule a bucket serving `deployment` holds."""
    return {
        "AllowedOrigins": list(ORIGINS[deployment]),
        "AllowedMethods": list(METHODS),
        "AllowedHeaders": list(REQUEST_HEADERS),
        "MaxAgeSeconds": MAX_AGE_SECONDS,
    }


def _normalised(rules: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`rules` in a form two equal configurations share, whatever order or case a store returns.

    Header names are case-insensitive and methods are uppercase by definition, lists are sets, an
    empty list means the same as an absent one, and a rule's `ID` is a label rather than a
    permission — so none of those differences is a difference in what the bucket allows.
    """
    shaped = []
    for entry in rules:
        shaped.append(
            {
                "origins": sorted(entry.get("AllowedOrigins", [])),
                "methods": sorted(method.upper() for method in entry.get("AllowedMethods", [])),
                "headers": sorted(header.lower() for header in entry.get("AllowedHeaders", [])),
                "expose": sorted(header.lower() for header in entry.get("ExposeHeaders", [])),
                "max_age": entry.get("MaxAgeSeconds"),
            }
        )
    return sorted(shaped, key=lambda item: json.dumps(item, sort_keys=True))


def current(client: S3Client, bucket: str) -> list[dict[str, Any]]:
    """The bucket's CORS rules as it reports them, or `[]` when it has none."""
    try:
        response = client.get_bucket_cors(Bucket=bucket)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "NoSuchCORSConfiguration":
            return []
        raise
    return [dict(entry) for entry in response.get("CORSRules", [])]


def reconcile(
    client: S3Client, bucket: str, deployment: Deployment, *, check: bool
) -> tuple[int, dict[str, Any]]:
    """Bring `bucket` to `deployment`'s rule — or, with `check`, only say whether it holds it."""
    wanted = [rule(deployment)]
    found = current(client, bucket)
    report: dict[str, Any] = {
        "bucket": bucket,
        "deployment": deployment.value,
        "wanted": wanted,
        "found": found,
    }
    if _normalised(found) == _normalised(wanted):
        return EXIT_OK, {**report, "outcome": "unchanged"}
    if check:
        return EXIT_DIFFERS, {**report, "outcome": "differs"}

    client.put_bucket_cors(Bucket=bucket, CORSConfiguration={"CORSRules": wanted})
    confirmed = current(client, bucket)
    if _normalised(confirmed) != _normalised(wanted):
        # The store accepted the write and reports something else. Reported rather than retried:
        # a store that rewrites a rule is one an operator has to look at.
        return EXIT_DIFFERS, {**report, "found_after": confirmed, "outcome": "not_confirmed"}
    return EXIT_OK, {**report, "found_after": confirmed, "outcome": "applied"}


def run(deployment: Deployment, *, check: bool) -> tuple[int, dict[str, Any]]:
    storage = ObjectStorage(load_settings(Environment.LOCAL))
    try:
        client, bucket = storage.client, storage.bucket
    except ObjectStorageNotConfiguredError as error:
        return EXIT_UNMEASURED, {"outcome": "not_measured", "error": str(error)}
    try:
        return reconcile(client, bucket, deployment, check=check)
    except ClientError as error:
        detail = error.response.get("Error", {})
        return EXIT_UNMEASURED, {
            "bucket": bucket,
            "outcome": "not_measured",
            "error": f"{detail.get('Code', 'error')}: {detail.get('Message', '')}".strip(),
            "hint": (
                "Reading or writing a bucket's CORS rule needs a bucket-administration token; "
                "the backend's own object read-and-write token is refused."
            ),
        }
    except BotoCoreError as error:
        return EXIT_UNMEASURED, {"bucket": bucket, "outcome": "not_measured", "error": str(error)}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bucket_cors",
        description=(
            "Give the object-storage bucket the CORS rule a browser needs to upload and read "
            "attachments directly, or check that it holds it."
        ),
    )
    parser.add_argument(
        "--environment",
        required=True,
        choices=[deployment.value for deployment in Deployment],
        help="which web origins the bucket serves",
    )
    parser.add_argument(
        "--check", action="store_true", help="read the bucket's rule and change nothing"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    status, payload = run(Deployment(arguments.environment), check=arguments.check)
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
