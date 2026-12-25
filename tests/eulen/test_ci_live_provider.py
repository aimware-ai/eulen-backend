"""Which CI run may spend provider credit, and how the test jobs hold their credentials.

`tests/eulen/inference/test_live_provider.py` is the one module that reaches a real provider. It
has a workflow of its own that only a person starts, so a push runs every other test and spends
nothing (§32.148). A skipped reproduction reads as a passed one, so that run is held to these
facts: the secrets reach it by name, all three, failing when any is absent and never interpolated
into a script; they are named by the steps that use them rather than written to the job-wide
environment; and the module fails rather than skips once they are there.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from eulen.inference.client import ProviderRejectedRequestError
from tests.eulen.inference import test_live_provider as live

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
LIVE_WORKFLOW = WORKFLOW.with_name("live-provider.yml")
LIVE = "tests/eulen/inference/test_live_provider.py"
SECRETS = ("INFERENCE_BASE_URL", "INFERENCE_API_KEY", "INFERENCE_MODEL")


def _job(name: str = "test") -> dict[str, Any]:
    """A job of the gate, or the paid tests' own (`live-provider`)."""
    job: dict[str, Any] = _jobs(LIVE_WORKFLOW if name == "live-provider" else WORKFLOW)[name]
    return job


def _jobs(path: Path = WORKFLOW) -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    return jobs


def _steps(job: str = "test") -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = _job(job)["steps"]
    return steps


def _step() -> dict[str, Any]:
    return next(
        step for step in _steps("live-provider") if step.get("name") == "Inference provider"
    )


def _pytest_run(job: str) -> str:
    run = next(step for step in _steps(job) if step.get("name") == "pytest")["run"]
    return str(run)


def test_nothing_that_starts_by_itself_can_spend_provider_credit() -> None:
    """So a merge never has a reason to skip the gate, as merges did before §32.148."""
    holding = set()
    for path in sorted(WORKFLOW.parent.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        by_hand_only = set(workflow[True]) == {"workflow_dispatch"}  # YAML reads `on` as true
        for name, job in workflow["jobs"].items():
            if _referenced_secrets(job) & BILLED:
                holding.add(name)
                asked = "github.event_name == 'workflow_dispatch'" in str(job.get("if"))
                assert by_hand_only or asked, f"{path.name}:{name}"

    assert {"live-provider", "calibrate"} <= holding


def test_the_gate_leaves_the_paid_tests_to_their_own_workflow() -> None:
    """Before any condition, so no way of starting the job brings them back."""
    before, _ = _pytest_run("test").split('if [ "$SKIP_DIAGRAM_BROWSER"')

    assert f'excluded="--ignore={LIVE}"' in before
    assert _pytest_run("live-provider").endswith(LIVE)


def test_no_job_a_pull_request_can_reach_names_the_ci_environment() -> None:
    """The isolation item 3 asks for, and the reason the test job is split in two.

    A `pull_request` run's ref is `refs/pull/N/merge`. A deployment branch policy matches the
    run's ref, and wildcards do not cross `/`, so once the `ci` environment carries one no
    policy can admit a pull request — a job naming the environment would be stopped before a
    test ran. The job that a pull request reaches therefore names none, and cannot read a
    secret even if a policy were absent.
    """
    reaching = {
        name
        for name, job in _jobs().items()
        if "pull_request" in str(job.get("if")) and "!=" not in str(job.get("if"))
    }

    # `if:` is not the only way in: an unconditional job is reached by every event.
    reaching |= {name for name, job in _jobs().items() if "if" not in job}
    assert reaching, "no job runs on a pull request; the gate has stopped gating"
    for name in sorted(reaching):
        assert "environment" not in _jobs()[name], name


def test_the_pull_request_job_names_no_credential_anywhere() -> None:
    job = _job("test-pull-request")

    assert _referenced_secrets(job) & CREDENTIALS == set()


def test_the_pull_request_job_ignores_exactly_the_modules_that_need_a_bucket() -> None:
    """The ignore list is derived from the conftest that skips without the variables.

    A module added to that fixture, or a new one that takes it, has to be acknowledged here
    — otherwise a pull request would run it, see it skip, and read the skip as a pass.
    """
    ignores = set(re.findall(r"--ignore=(\S+)", _pytest_run("test-pull-request")))

    assert ignores == CREDENTIAL_MODULES


def test_both_test_jobs_run_whatever_the_event() -> None:
    """One of the two always runs, or the gate has stopped gating for that event."""
    jobs = _jobs()
    conditions = {name: str(jobs[name].get("if")) for name in ("test", "test-pull-request")}

    assert "github.event_name != 'pull_request'" in conditions["test"]
    assert "github.event_name == 'pull_request'" in conditions["test-pull-request"]
    assert "environment" not in jobs["test-pull-request"]


def test_build_waits_for_whichever_test_job_this_run_had() -> None:
    build = _jobs()["build"]

    assert {"test", "test-pull-request"} <= set(build["needs"])
    assert "needs.test.result == 'success'" in str(build["if"])
    assert "needs.test-pull-request.result == 'success'" in str(build["if"])


def test_build_still_stops_on_a_failed_audit_or_workflow_scan() -> None:
    """`always()` over a `needs` list excuses every dependency, not only the one it was for.

    It is here because the test pair is an either/or, and without it a failed `audit` or
    `workflow-security` would reach `build` — the gate reading green while a dependency
    audit or the workflow scan had failed.
    """
    condition = str(_jobs()["build"]["if"])

    for dependency in ("audit", "workflow-security"):
        assert f"needs.{dependency}.result != 'failure'" in condition, dependency
        assert f"needs.{dependency}.result != 'cancelled'" in condition, dependency


def test_the_pull_request_job_does_not_enforce_the_floor_over_the_omitted_modules() -> None:
    """`pyproject.toml` sets `fail_under = 95`, so a bare `coverage report` is the floor.

    Nine modules are omitted here because they cannot run without a bucket, and an aggregate
    percentage over a suite that omits them measures the omission, not the codebase. The step
    must therefore override it — and must not upload, which would read a repository-scope
    secret in a job whose whole reason for existing is that it reads none.
    """
    steps = _steps("test-pull-request")
    coverage = [str(step.get("run")) for step in steps if "coverage report" in str(step.get("run"))]

    assert coverage == ["uv run --frozen coverage report --fail-under=0"]
    assert _referenced_secrets(steps) == set(), "the job's only secret reads are R2_CI_*"


def test_evidence_waits_for_whichever_test_job_this_run_had() -> None:
    """Same either/or as `build`, for the same reason: a dispatch's ref is not this job's
    subject, and a skipped `test` must not lose the evidence to a dependency result."""
    evidence = _jobs()["evidence"]

    assert {"test", "test-pull-request"} <= set(evidence["needs"])
    assert "needs.test.result != 'failure'" in str(evidence["if"])
    assert "needs.test-pull-request.result != 'failure'" in str(evidence["if"])
    assert "github.event_name == 'workflow_dispatch'" in str(evidence["if"])


def test_the_live_job_takes_all_three_from_the_repository_secrets() -> None:
    step = _step()

    assert sorted(str(value) for value in step["env"].values()) == sorted(
        "${{ secrets." + name + " }}" for name in SECRETS
    )
    assert "if" not in step, "a conditional step could be skipped into a green run"


def test_the_step_stops_the_run_when_any_is_missing() -> None:
    script = str(_step()["run"])

    assert script.count("exit 1") == 1 and '[ -z "$BASE_URL" ]' in script
    assert all(f'-z "${variable}"' in script for variable in ("API_KEY", "MODEL"))
    assert "secrets." not in script, "a secret interpolated into a script is script, not data"


CREDENTIALS = {
    "INFERENCE_BASE_URL",
    "INFERENCE_API_KEY",
    "INFERENCE_MODEL",
    "OBJECT_STORAGE_ENDPOINT",
    "OBJECT_STORAGE_ACCESS_KEY_ID",
    "OBJECT_STORAGE_SECRET_ACCESS_KEY",
    "OBJECT_STORAGE_BUCKET",
}
"""Both credential sets a test job holds: the live provider's and object storage's."""

BILLED = {"INFERENCE_API_KEY", "MODEL_GATEWAY_API_KEY", "WEB_SEARCH_API_KEY"}
"""The keys whose use costs money."""

PROVIDER = {"INFERENCE_BASE_URL", "INFERENCE_API_KEY", "INFERENCE_MODEL"}
STORAGE = {
    "OBJECT_STORAGE_ENDPOINT",
    "OBJECT_STORAGE_ACCESS_KEY_ID",
    "OBJECT_STORAGE_SECRET_ACCESS_KEY",
    "OBJECT_STORAGE_BUCKET",
}

CREDENTIAL_MODULES = {
    "tests/eulen/analytics/test_account_export.py",
    "tests/eulen/chat/test_attachments.py",
    "tests/eulen/chat/test_citation_page.py",
    "tests/eulen/chat/test_ingestion.py",
    "tests/eulen/data/test_objects.py",
    "tests/eulen/data/test_registration.py",
    LIVE,
    "tests/eulen/knowledge/ingestion/test_batch.py",
    "tests/eulen/knowledge/ingestion/test_jobs.py",
    "tests/eulen/knowledge/test_jobs.py",
    "tests/eulen/workspace/test_erase.py",
    "tests/eulen/workspace/test_export_formats.py",
    "tests/eulen/workspace/test_export_lifecycle.py",
    "tests/eulen/workspace/test_exports.py",
    "tests/eulen/workspace/test_library_contract.py",
    "tests/eulen/workspace/test_library_ingestion.py",
    "tests/eulen/workspace/test_library_routes.py",
    "tests/eulen/workspace/test_reference_import_jobs.py",
    "tests/eulen/workspace/test_reference_manager_routes.py",
}
"""Every module that cannot run without a real bucket or the live provider.

Eighteen of them reach a fixture that skips when the four variables are absent — not only the
eleven that name one directly, since `bucket`, `stored`, `with_storage` and `written` are built
on `object_storage_environment` and inherit its skip; the `test` job reaches all eighteen with
the credentials present. The nineteenth, `test_live_provider.py`, is §32.10's reproduction
against the real route, and only `live-provider.yml` reaches it. A pull request reaches none.

This list is checked against the fixture graph in
`test_the_ignore_list_matches_the_modules_that_actually_need_them`, so it cannot drift."""

SECRET_REFERENCE = re.compile(r"secrets(?:\.([A-Za-z0-9_]+)|\[\s*['\"]([A-Za-z0-9_]+)['\"]\s*\])")
"""A secret by dot access or by index. The second form is the one a name-only regex misses."""


def _referenced_secrets(surface: object) -> set[str]:
    return {
        dot or indexed
        for dot, indexed in SECRET_REFERENCE.findall(str(surface))
        if (dot or indexed)
    }


def _secret_readers(job: str) -> dict[str, set[str]]:
    """Every step that can read a credential, by step name, from any field reaching a shell.

    `env:`, `with:` and `run:` are all scanned, because all three reach the shell or the
    called action — a guard that looked only at `env:` would miss a credential handed to an
    action's input or interpolated into a command.
    """
    readers: dict[str, set[str]] = {}
    for step in _steps(job):
        surface = {key: step.get(key) for key in ("env", "with", "run")}
        found = _referenced_secrets(surface) & CREDENTIALS
        if found:
            readers[str(step.get("name"))] = found
    return readers


def _fixture_graph() -> dict[str, set[str]]:
    """Every fixture in the tree, by name, with the fixtures it takes.

    Read from the source rather than assumed: a fixture is any decorated function, wherever it
    lives, not only the ones in a `conftest.py` — `with_storage` and `written` are module-level
    fixtures that reach the bucket, and a scan limited to conftests would miss them.
    """
    graph: dict[str, set[str]] = {}
    for path in sorted((ROOT / "tests").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            decorated = any(
                isinstance(decorator, ast.Attribute) and decorator.attr == "fixture"
                for decorator in node.decorator_list
            )
            if decorated:
                graph[node.name] = {argument.arg for argument in node.args.args}
    return graph


def _credential_fixtures() -> set[str]:
    """The transitive closure of the fixture that skips without a bucket.

    A fixture built on `object_storage_environment` skips with it, and so does anything built
    on that fixture. One level is not enough — `bucket` and `stored` are two and three deep.
    """
    graph = _fixture_graph()
    tainted = {"object_storage_environment"}
    while True:
        grown = tainted | {name for name, takes in graph.items() if takes & tainted}
        if grown == tainted:
            return tainted
        tainted = grown


def test_the_ignore_list_matches_the_modules_that_actually_need_them() -> None:
    """Derived from the source rather than trusted, so the two cannot drift apart.

    A test module that takes a credential-backed fixture skips when the bucket is absent, and
    the pull request job runs everything it is not told to ignore — so a module that starts
    taking one and is not listed here would skip there and read as a pass.
    """
    tainted = _credential_fixtures()
    assert {"storage", "storage_settings", "bucket", "stored"} <= tainted
    discovered: set[str] = set()
    for path in sorted((ROOT / "tests").rglob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                names = {argument.arg for argument in node.args.args}
                if tainted & names:
                    discovered.add(path.relative_to(ROOT).as_posix())

    assert discovered == CREDENTIAL_MODULES - {LIVE}


def test_the_credentials_are_read_only_by_their_presence_check_and_the_tests() -> None:
    """A credential reaches the run by two routes and no others.

    The presence check proves it exists, failing by name when it does not; the pytest step
    is what gives it to the tests, in its own `env:`. Every other step of the job reaches
    neither — which is the whole point of narrowing it from the job-wide `$GITHUB_ENV`.
    """
    assert _secret_readers("test") == {"Object storage": STORAGE, "pytest": STORAGE}
    assert _secret_readers("live-provider") == {"Inference provider": PROVIDER, "pytest": PROVIDER}


@pytest.mark.parametrize("name", ["test", "live-provider"])
def test_the_job_itself_binds_no_credential(name: str) -> None:
    """A job-level `env:` would be inherited by every step, which no per-step scan would see.

    `services.*` carries its own environment too, and a credential there reaches a container
    the tests talk to rather than the runner — checked for the same reason, since the
    assertion above can only ever see the steps.
    """
    job = _job(name)

    assert _referenced_secrets(job.get("env")) & CREDENTIALS == set()
    for image, service in (job.get("services") or {}).items():
        assert _referenced_secrets(service.get("env")) & CREDENTIALS == set(), image


@pytest.mark.parametrize("job", ["test", "live-provider"])
def test_no_step_holding_a_credential_writes_it_to_the_job_wide_environment(job: str) -> None:
    """`$GITHUB_ENV` outlives the step that writes it and is readable by every later one.

    Keyed on the *binding* rather than on a variable name: a step that has the secret in its
    `env:` under any name, and mentions `$GITHUB_ENV`, can put it there — the script need
    never say `INFERENCE_` or `OBJECT_STORAGE_` for that to happen.
    """
    holders = set(_secret_readers(job))

    writers = [
        str(step.get("name"))
        for step in _steps(job)
        if str(step.get("name")) in holders
        and (
            "$GITHUB_ENV" in str(step.get("run", ""))
            or "$GITHUB_OUTPUT" in str(step.get("run", ""))
        )
    ]

    assert writers == []


def test_the_job_wide_guard_would_catch_an_aliased_write() -> None:
    """Proves the guard above, on a step shaped the way the defect would look: a credential
    bound under a harmless name, then written to `$GITHUB_ENV` by that name."""
    step: dict[str, Any] = {
        "name": "Aliased",
        "env": {"SOMETHING": "${{ secrets['INFERENCE_API_KEY'] }}"},
        "run": 'echo "HARMLESS=$SOMETHING" >> "$GITHUB_ENV"',
    }

    assert _referenced_secrets({key: step.get(key) for key in ("env", "with", "run")}) & CREDENTIALS


def test_the_variables_exist_before_pytest_reads_them() -> None:
    names = [step.get("name") for step in _steps("live-provider")]

    assert names.index("Inference provider") < names.index("pytest")


def test_pytest_is_given_the_provider_itself() -> None:
    """The check proves they exist; without this the test step would still read nothing."""
    environment = next(s for s in _steps("live-provider") if s.get("name") == "pytest")["env"]

    assert environment == {name: "${{ secrets." + name + " }}" for name in SECRETS}
    assert "secrets." not in _pytest_run("live-provider")


def test_a_missing_provider_skips_on_a_developer_s_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(live, "AMBIENT_ENVIRONMENT", {})

    with pytest.raises(pytest.skip.Exception, match="No inference provider configured"):
        live.require_provider()


def test_a_missing_provider_fails_under_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(live, "AMBIENT_ENVIRONMENT", {"INFERENCE_MODEL": "m"})

    with pytest.raises(pytest.fail.Exception, match="INFERENCE_BASE_URL, INFERENCE_API_KEY"):
        live.require_provider()


def test_a_configured_provider_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(live, "AMBIENT_ENVIRONMENT", dict.fromkeys(SECRETS, "x"))

    live.require_provider()


@pytest.mark.parametrize(
    ("ci", "outcome"), [(None, pytest.skip.Exception), ("1", pytest.fail.Exception)]
)
def test_an_unfunded_account_skips_locally_and_fails_under_ci(
    monkeypatch: pytest.MonkeyPatch, ci: str | None, outcome: type[BaseException]
) -> None:
    """A 402 means the reproduction did not run; only a person at a keyboard may defer it."""
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)
    refusal = ProviderRejectedRequestError(live.PAYMENT_REQUIRED, "payment required")

    with pytest.raises(outcome):
        live._skip_if_unfunded(refusal)


def test_any_other_refusal_is_a_defect_whether_or_not_it_is_ci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CI", raising=False)
    refusal = ProviderRejectedRequestError(422, "unprocessable")

    with pytest.raises(ProviderRejectedRequestError):
        live._skip_if_unfunded(refusal)
