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


def test_the_check_exports_nothing_to_the_job_wide_environment() -> None:
    """`$GITHUB_ENV` is job-wide: a credential written there is readable by every later step.

    The presence check proves the secrets exist; the pytest step is what names them, in
    its own `env:`, so the other steps of the job hold no key at all.
    """
    assert '>> "$GITHUB_ENV"' not in str(_step()["run"])


def test_the_credentials_are_named_only_by_the_step_that_runs_the_tests() -> None:
    secret_names = {"INFERENCE_BASE_URL", "INFERENCE_API_KEY", "INFERENCE_MODEL"}
    holders = sorted(
        str(step["name"])
        for step in _steps()
        if secret_names & set(re.findall(r"secrets\.([A-Z0-9_]+)", str(step.get("env", {}))))
    )

    assert holders == ["Inference provider", "pytest"]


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
