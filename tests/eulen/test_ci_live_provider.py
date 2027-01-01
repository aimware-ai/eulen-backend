"""Which CI run may spend provider credit, and how the test jobs hold their credentials.

`tests/eulen/inference/test_live_provider.py` is the one module that reaches a real provider. It
has a workflow of its own that only a person starts, so a push runs every other test and spends
nothing (§32.148). A skipped reproduction reads as a passed one, so that run is held to these
facts: the secrets reach it by name, all three, failing when any is absent and never interpolated
into a script; they are named by the steps that use them rather than written to the job-wide
environment; and the module fails rather than skips once they are there.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from eulen.inference.client import ProviderRejectedRequestError
from tests import conftest
from tests.eulen.inference import test_live_provider as live

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
LIVE_WORKFLOW = WORKFLOW.with_name("live-provider.yml")
LIVE = "tests/eulen/inference/test_live_provider.py"
PULL_REQUEST_JOBS = ("test-pull-request", "test-pull-request-storage")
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


def test_the_pull_request_jobs_read_no_secret_at_all() -> None:
    for name in PULL_REQUEST_JOBS:
        assert _referenced_secrets(_job(name)) == set(), name


def test_between_them_the_pull_request_jobs_run_every_module_but_the_paid_one() -> None:
    """What one ignores the other runs, so nothing is run nowhere, and a new module runs in the
    first without being named. If it needs a bucket it fails there until it is listed in both
    (`object_storage_environment`)."""
    first, second = (_pytest_run(name) for name in PULL_REQUEST_JOBS)
    named = re.compile(r"(?<![=\w])tests/\S+")
    ignored = re.findall(r"--ignore=(\S+)", first)

    assert sorted(ignored) == sorted([LIVE, *named.findall(second)])
    assert named.findall(first) == [], "a selection would leave a new module out"
    for command in (first, second):
        assert re.search(r"\s(-k|-m|--deselect)\b", command) is None
    assert "--ignore" not in second


def test_the_storage_job_has_a_store_of_its_own_before_its_tests() -> None:
    """Every variable the storage tests read is given, as a literal; the image is pinned by
    digest; and no step may fail without failing the job."""
    job = _job("test-pull-request-storage")
    steps = _steps("test-pull-request-storage")
    names = [step.get("name") for step in steps]
    store = steps[names.index("Object storage (throwaway)")]

    assert set(job["env"]) >= STORAGE
    assert all("${{" not in str(job["env"][name]) for name in STORAGE)
    assert re.search(r":v[\d.]+@sha256:[0-9a-f]{64}$", store["env"]["IMAGE"])
    assert names.index("Object storage (throwaway)") < names.index("pytest")
    assert not any("continue-on-error" in step for step in (job, *steps))


def test_missing_object_storage_fails_in_ci_and_skips_on_a_developers_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = inspect.unwrap(conftest.object_storage_environment)

    monkeypatch.setattr(conftest, "AMBIENT_ENVIRONMENT", {"CI": "true"})
    with pytest.raises(pytest.fail.Exception, match="CI may not skip"):
        configured()

    monkeypatch.setattr(conftest, "AMBIENT_ENVIRONMENT", {})
    with pytest.raises(pytest.skip.Exception):
        configured()


def test_the_test_jobs_run_whatever_the_event() -> None:
    """`test` or the pull request's pair always runs, or the gate has stopped gating for that
    event."""
    jobs = _jobs()

    assert "github.event_name != 'pull_request'" in str(jobs["test"]["if"])
    for name in PULL_REQUEST_JOBS:
        assert jobs[name]["if"] == "${{ github.event_name == 'pull_request' }}"
        assert "environment" not in jobs[name]


def test_build_waits_for_whichever_test_jobs_this_run_had() -> None:
    """Both of a pull request's, so a failed storage test stops it as any other does."""
    build = _jobs()["build"]

    assert {"test", *PULL_REQUEST_JOBS} <= set(build["needs"])
    assert (
        "(needs.test.result == 'success' || (needs.test-pull-request.result == 'success' && "
        "needs.test-pull-request-storage.result == 'success')) &&"
    ) in " ".join(str(build["if"]).split())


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


def test_neither_pull_request_job_enforces_the_floor_over_its_part_of_the_suite() -> None:
    """`pyproject.toml` sets `fail_under = 95`, so a bare `coverage report` is the floor.

    An aggregate percentage over part of the suite measures the split, not the codebase, so the
    step overrides it and `test` enforces it on `main`."""
    reports = [
        str(step["run"])
        for name in PULL_REQUEST_JOBS
        for step in _steps(name)
        if "coverage" in str(step.get("run"))
    ]

    assert reports == ["uv run --frozen coverage report --fail-under=0"]


def test_evidence_waits_for_whichever_test_jobs_this_run_had() -> None:
    """Same either/or as `build`, for the same reason: a dispatch's ref is not this job's
    subject, and a skipped `test` must not lose the evidence to a dependency result."""
    evidence = _jobs()["evidence"]

    assert {"test", *PULL_REQUEST_JOBS} <= set(evidence["needs"])
    for name in ("test", *PULL_REQUEST_JOBS):
        assert f"needs.{name}.result != 'failure'" in str(evidence["if"])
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
