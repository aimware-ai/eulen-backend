"""The bucket's CORS rule: what it allows, that applying it is idempotent, and that a command
which never reached the bucket says so (§4.3).

The S3 client is `botocore`'s own `Stubber` over a real client, so every request the command
makes is checked against the S3 model — a misspelt field or an operation S3 does not have fails
here, not against a bucket. What a store then *does* with the rule (answering a preflight,
refusing an unlisted origin) is the store's behaviour, recorded in `OPERATIONS.md` where it was
observed, and is not something a stub can prove.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from botocore.stub import Stubber

from config import Environment, load_settings
from eulen.data.objects import ObjectStorage
from tools import bucket_cors
from tools.bucket_cors import Deployment

BUCKET = "eulen-test"

API_PREVIEW_PATTERN = re.compile(
    r"^https://(web|site)-eulen-frontend-pr-[1-9][0-9]{0,3}\.up\.railway\.app$"
)
"""The API's staging `CORS_ALLOWED_ORIGIN_REGEX` (`OPERATIONS.md`, "Browser origins")."""


def _matches(pattern: str, origin: str) -> bool:
    """Whether a bucket admits `origin` under `pattern`: one `*`, matching any run of characters,
    dots included — Cloudflare R2's documented rule, and S3's."""
    if pattern.count("*") > 1:
        raise AssertionError(f"{pattern} has more than one wildcard, which neither store accepts")
    head, star, tail = pattern.partition("*")
    if not star:
        return origin == pattern
    return (
        len(origin) >= len(head) + len(tail) and origin.startswith(head) and origin.endswith(tail)
    )


def _admitted(deployment: Deployment, origin: str) -> bool:
    return any(_matches(pattern, origin) for pattern in bucket_cors.ORIGINS[deployment])


@pytest.fixture
def client() -> Any:
    return boto3.client(
        "s3",
        endpoint_url="https://storage.invalid",
        region_name="auto",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )


@pytest.fixture
def stub(client: Any) -> Iterator[Stubber]:
    with Stubber(client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def _no_rule(stub: Stubber) -> None:
    stub.add_client_error(
        "get_bucket_cors",
        service_error_code="NoSuchCORSConfiguration",
        http_status_code=404,
        expected_params={"Bucket": BUCKET},
    )


def _rule_found(stub: Stubber, rules: list[dict[str, Any]]) -> None:
    stub.add_response("get_bucket_cors", {"CORSRules": rules}, {"Bucket": BUCKET})


class TestTheRule:
    def test_allows_the_upload_and_the_read_and_nothing_else(self) -> None:
        for deployment in Deployment:
            entry = bucket_cors.rule(deployment)
            assert entry["AllowedMethods"] == ["PUT", "GET"]
            assert entry["AllowedHeaders"] == ["content-type"]
            assert "ExposeHeaders" not in entry
            assert entry["MaxAgeSeconds"] == 300

    def test_a_preflight_is_cached_no_longer_than_a_presigned_url_lives(self) -> None:
        ttl = load_settings(Environment.TEST).object_storage_presigned_ttl_seconds
        assert ttl >= bucket_cors.MAX_AGE_SECONDS

    def test_never_names_a_header_the_browser_will_not_ask_for(self) -> None:
        # `Content-Length` is a forbidden request-header (Fetch): the browser sets it and never
        # lists it in `Access-Control-Request-Headers`, so naming it would allow nothing.
        assert "content-length" not in bucket_cors.REQUEST_HEADERS

    def test_production_admits_only_the_production_app(self) -> None:
        assert bucket_cors.ORIGINS[Deployment.PRODUCTION] == ("https://app.eulen.ai",)
        # The marketing site never touches storage, in either environment.
        assert not _admitted(Deployment.PRODUCTION, "https://eulen.ai")
        assert not _admitted(Deployment.PRODUCTION, "https://app-staging.eulen.ai")
        assert not _admitted(
            Deployment.PRODUCTION, "https://web-eulen-frontend-pr-24.up.railway.app"
        )
        assert not _admitted(Deployment.PRODUCTION, "http://localhost:5173")

    def test_staging_admits_every_app_origin_the_api_admits_there(self) -> None:
        for origin in ("https://app.eulen.ai", "https://app-staging.eulen.ai"):
            assert _admitted(Deployment.STAGING, origin)
        for number in (1, 9, 24, 999, 9999):
            origin = f"https://web-eulen-frontend-pr-{number}.up.railway.app"
            assert API_PREVIEW_PATTERN.fullmatch(origin)
            assert _admitted(Deployment.STAGING, origin)

    @pytest.mark.parametrize(
        "origin",
        [
            "http://web-eulen-frontend-pr-24.up.railway.app",
            "https://api-eulen-frontend-pr-24.up.railway.app",
            "https://web-eulen-backend-pr-24.up.railway.app",
            "https://web-eulen-frontend-pr-24.up.railway.app.example.com",
            "https://web-eulen-frontend-pr-24.example.com",
            # The marketing site and its previews: the API admits them, the bucket does not.
            "https://eulen.ai",
            "https://staging.eulen.ai",
            "https://site-eulen-frontend-pr-24.up.railway.app",
            "https://example.com",
            "null",
            "http://localhost:5173",
        ],
    )
    def test_staging_refuses_the_lookalikes(self, origin: str) -> None:
        assert not _admitted(Deployment.STAGING, origin)

    @pytest.mark.parametrize(
        "origin",
        [
            "https://web-eulen-frontend-pr-x.up.railway.app",
            "https://web-eulen-frontend-pr-1.x.up.railway.app",
        ],
    )
    def test_staging_admits_what_a_single_wildcard_cannot_exclude(self, origin: str) -> None:
        # The accepted trade-off `PREVIEW_ORIGIN` states: the API's pattern refuses these and the
        # bucket's cannot, because a bucket takes one wildcard and no regular expression.
        assert not API_PREVIEW_PATTERN.fullmatch(origin)
        assert _admitted(Deployment.STAGING, origin)

    def test_local_names_each_development_and_test_origin(self) -> None:
        assert bucket_cors.ORIGINS[Deployment.LOCAL] == (
            "http://localhost:5173",
            "http://localhost:8080",
            "http://127.0.0.1:4180",
        )
        assert not _admitted(Deployment.LOCAL, "https://app.eulen.ai")

    def test_every_origin_is_a_bare_origin_with_at_most_one_wildcard(self) -> None:
        shape = re.compile(r"^https?://[^/*:]*\*?[^/*:]*(:[0-9]+)?$")
        for origins in bucket_cors.ORIGINS.values():
            for origin in origins:
                assert shape.fullmatch(origin), origin


class TestReconcile:
    def test_a_bucket_with_no_rule_is_given_it_and_read_back(
        self, client: Any, stub: Stubber
    ) -> None:
        wanted = bucket_cors.rule(Deployment.PRODUCTION)
        _no_rule(stub)
        stub.add_response(
            "put_bucket_cors",
            {},
            {"Bucket": BUCKET, "CORSConfiguration": {"CORSRules": [wanted]}},
        )
        _rule_found(stub, [dict(wanted)])

        status, report = bucket_cors.reconcile(client, BUCKET, Deployment.PRODUCTION, check=False)

        assert status == bucket_cors.EXIT_OK
        assert report["outcome"] == "applied"
        assert report["found"] == []

    def test_a_bucket_already_holding_it_is_left_alone(self, client: Any, stub: Stubber) -> None:
        # Returned in another order and case, with an ID — the same permission.
        _rule_found(
            stub,
            [
                {
                    "ID": "browser",
                    "AllowedOrigins": ["https://app.eulen.ai"],
                    "AllowedMethods": ["GET", "PUT"],
                    "AllowedHeaders": ["Content-Type"],
                    "ExposeHeaders": [],
                    "MaxAgeSeconds": 300,
                }
            ],
        )

        status, report = bucket_cors.reconcile(client, BUCKET, Deployment.PRODUCTION, check=False)

        assert status == bucket_cors.EXIT_OK
        assert report["outcome"] == "unchanged"

    def test_a_different_rule_is_replaced(self, client: Any, stub: Stubber) -> None:
        wanted = bucket_cors.rule(Deployment.STAGING)
        _rule_found(stub, [{"AllowedOrigins": ["*"], "AllowedMethods": ["GET"]}])
        stub.add_response(
            "put_bucket_cors",
            {},
            {"Bucket": BUCKET, "CORSConfiguration": {"CORSRules": [wanted]}},
        )
        _rule_found(stub, [dict(wanted)])

        status, report = bucket_cors.reconcile(client, BUCKET, Deployment.STAGING, check=False)

        assert status == bucket_cors.EXIT_OK
        assert report["outcome"] == "applied"

    def test_a_store_that_reports_something_else_after_the_write_is_not_confirmed(
        self, client: Any, stub: Stubber
    ) -> None:
        wanted = bucket_cors.rule(Deployment.LOCAL)
        _no_rule(stub)
        stub.add_response(
            "put_bucket_cors",
            {},
            {"Bucket": BUCKET, "CORSConfiguration": {"CORSRules": [wanted]}},
        )
        _no_rule(stub)

        status, report = bucket_cors.reconcile(client, BUCKET, Deployment.LOCAL, check=False)

        assert status == bucket_cors.EXIT_DIFFERS
        assert report["outcome"] == "not_confirmed"

    def test_check_reports_a_difference_and_writes_nothing(
        self, client: Any, stub: Stubber
    ) -> None:
        _no_rule(stub)  # and no put_bucket_cors queued: a write would fail the stub

        status, report = bucket_cors.reconcile(client, BUCKET, Deployment.PRODUCTION, check=True)

        assert status == bucket_cors.EXIT_DIFFERS
        assert report["outcome"] == "differs"

    def test_check_passes_on_a_bucket_holding_the_rule(self, client: Any, stub: Stubber) -> None:
        _rule_found(stub, [dict(bucket_cors.rule(Deployment.LOCAL))])

        status, _ = bucket_cors.reconcile(client, BUCKET, Deployment.LOCAL, check=True)

        assert status == bucket_cors.EXIT_OK


class TestNotMeasured:
    def test_no_storage_configured(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for name in (
            "OBJECT_STORAGE_ENDPOINT",
            "OBJECT_STORAGE_ACCESS_KEY_ID",
            "OBJECT_STORAGE_SECRET_ACCESS_KEY",
            "OBJECT_STORAGE_BUCKET",
        ):
            monkeypatch.delenv(name, raising=False)

        status = bucket_cors.main(["--environment", "production", "--check"])

        assert status == bucket_cors.EXIT_UNMEASURED
        assert json.loads(capsys.readouterr().out)["outcome"] == "not_measured"

    def test_a_credential_that_may_not_read_the_rule(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, stub: Stubber
    ) -> None:
        stub.add_client_error(
            "get_bucket_cors",
            service_error_code="AccessDenied",
            service_message="Access Denied",
            http_status_code=403,
            expected_params={"Bucket": BUCKET},
        )
        monkeypatch.setenv("OBJECT_STORAGE_ENDPOINT", "https://storage.invalid")
        monkeypatch.setenv("OBJECT_STORAGE_ACCESS_KEY_ID", "test")
        monkeypatch.setenv("OBJECT_STORAGE_SECRET_ACCESS_KEY", "test")
        monkeypatch.setenv("OBJECT_STORAGE_BUCKET", BUCKET)
        monkeypatch.setattr(ObjectStorage, "client", property(lambda _: client))

        status, report = bucket_cors.run(Deployment.PRODUCTION, check=False)

        assert status == bucket_cors.EXIT_UNMEASURED
        assert report["outcome"] == "not_measured"
        assert report["error"].startswith("AccessDenied")

    def test_a_store_that_cannot_be_reached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def unreachable(*_: Any, **__: Any) -> Any:
            raise EndpointConnectionError(endpoint_url="https://storage.invalid")

        monkeypatch.setenv("OBJECT_STORAGE_ENDPOINT", "https://storage.invalid")
        monkeypatch.setenv("OBJECT_STORAGE_ACCESS_KEY_ID", "test")
        monkeypatch.setenv("OBJECT_STORAGE_SECRET_ACCESS_KEY", "test")
        monkeypatch.setenv("OBJECT_STORAGE_BUCKET", BUCKET)
        monkeypatch.setattr(bucket_cors, "reconcile", unreachable)

        status, report = bucket_cors.run(Deployment.STAGING, check=True)

        assert status == bucket_cors.EXIT_UNMEASURED
        assert report["outcome"] == "not_measured"
        assert "storage.invalid" in report["error"]
