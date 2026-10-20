"""How the live-provider reproduction reaches CI, and what happens when it cannot run.

`tests/eulen/inference/test_live_provider.py` is the one module that reaches a real provider. It
skipped in every CI run until its three variables were injected, and a skipped reproduction reads
as a passed one, so what is asserted here is the set of facts that keep it honest: the secrets
reach the job by name, all three, failing when any is absent and never interpolated into a script;
they are named by the pytest step alone rather than written to the job-wide environment; and the
module fails rather than skips once they are there.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from eulen.inference.client import ProviderRejectedRequestError
from tests.eulen.inference import test_live_provider as live

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
SECRETS = ("INFERENCE_BASE_URL", "INFERENCE_API_KEY", "INFERENCE_MODEL")


def _steps() -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"][
        "test"
    ]["steps"]
    return steps


def _step() -> dict[str, Any]:
    return next(step for step in _steps() if step.get("name") == "Inference provider")


def test_the_test_job_takes_all_three_from_the_repository_secrets() -> None:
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
"""Both credential sets the `test` job holds: the live provider's and object storage's."""

PRESENCE_CHECKS = {"Inference provider", "Object storage"}


def _secret_readers() -> dict[str, set[str]]:
    """Every step that can read a secret, by step name, from any field that reaches a shell.

    `env:` and `with:` are interpolated into the step and `run:` is the script itself, so
    all three are scanned — a guard that looked only at `env:` would miss a secret passed to
    an action's input or interpolated into a command.
    """
    readers: dict[str, set[str]] = {}
    for step in _steps():
        surface = str({key: step.get(key) for key in ("env", "with", "run")})
        found = set(re.findall(r"secrets\.([A-Z0-9_]+)", surface)) & CREDENTIALS
        if found:
            readers[str(step.get("name"))] = found
    return readers


def test_the_credentials_are_read_only_by_their_presence_check_and_the_tests() -> None:
    """A credential reaches the run by two routes and no others.

    The presence check proves it exists, failing by name when it does not; the pytest step
    is what gives it to the tests, in its own `env:`. Every other step of the job reaches
    neither — which is the whole point of narrowing it from the job-wide `$GITHUB_ENV`.
    """
    provider = {"INFERENCE_BASE_URL", "INFERENCE_API_KEY", "INFERENCE_MODEL"}
    storage = {
        "OBJECT_STORAGE_ENDPOINT",
        "OBJECT_STORAGE_ACCESS_KEY_ID",
        "OBJECT_STORAGE_SECRET_ACCESS_KEY",
        "OBJECT_STORAGE_BUCKET",
    }

    assert _secret_readers() == {
        "Inference provider": provider,
        "Object storage": storage,
        "pytest": provider | storage,
    }


def test_no_step_writes_a_credential_into_the_job_wide_environment() -> None:
    """`$GITHUB_ENV` outlives the step that writes it, and is readable by every later one."""
    writers = [
        str(step.get("name"))
        for step in _steps()
        if "$GITHUB_ENV" in str(step.get("run", ""))
        and re.search(r"OBJECT_STORAGE_|INFERENCE_", str(step.get("run", "")))
    ]

    assert writers == []


def test_the_variables_exist_before_pytest_reads_them() -> None:
    names = [step.get("name") for step in _steps()]

    assert names.index("Inference provider") < names.index("pytest")


def test_pytest_is_given_the_provider_itself() -> None:
    """The check proves they exist; without this the test step would still read nothing."""
    environment = next(step for step in _steps() if step.get("name") == "pytest")["env"]

    for name in SECRETS:
        assert environment[name] == "${{ secrets." + name + " }}"
    assert "secrets." not in str(next(s for s in _steps() if s.get("name") == "pytest")["run"])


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
