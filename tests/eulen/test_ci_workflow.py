"""The one place CI may be told not to build the diagram browser, and everything it may not do.

The `Diagram browser` step builds a Docker image on the runner before pytest, so a builder outage
(`DeadlineExceeded`) fails the `Test` job before a test runs. `skip_diagram_browser` lets a
**scoped manual dispatch** go on without it. What is asserted here is the other half of that
sentence: the full gate that merges to `main` cannot be told to, nothing else is relaxed, and the
exclusion is stated and checked rather than left to look like a pass.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def _workflow() -> Any:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps() -> dict[str, dict[str, Any]]:
    return {step["name"]: step for step in _workflow()["jobs"]["test"]["steps"] if "name" in step}


def test_the_option_is_a_dispatch_input_that_is_off_by_default() -> None:
    triggers = _workflow().get("on") or _workflow()[True]  # PyYAML reads the key `on` as True
    option = triggers["workflow_dispatch"]["inputs"]["skip_diagram_browser"]

    assert option["type"] == "boolean"
    assert option["default"] is False
    assert "push" in triggers and "pull_request" in triggers
    assert "inputs" not in triggers["push"] and "inputs" not in (triggers["pull_request"] or {})


def test_a_dispatch_declares_no_more_inputs_than_github_accepts() -> None:
    """GitHub refuses every dispatch of a workflow declaring more than 25 inputs (HTTP 422,
    "you may only define up to 25 `inputs`"), and says so only when one is dispatched: a push
    still runs, so two branches each adding an input merge into a workflow nobody can dispatch.
    That happened on 2026-12-16, when main held 24 and `answer_generation` brought two."""
    triggers = _workflow().get("on") or _workflow()[True]

    assert len(triggers["workflow_dispatch"]["inputs"]) <= 25


def test_only_a_manual_dispatch_that_asks_skips_the_image_build() -> None:
    condition = _steps()["Diagram browser"]["if"]

    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "inputs.skip_diagram_browser" in condition
    assert condition.removeprefix("${{").lstrip().startswith("!(")


def test_no_other_step_of_the_test_job_can_be_skipped_by_it() -> None:
    """Preserved: every unrelated required check still runs."""
    others = {
        name: step
        for name, step in _steps().items()
        if name not in {"Diagram browser", "Diagram browser skipped (scoped dispatch)"}
    }

    assert others
    for name, step in others.items():
        assert "skip_diagram_browser" not in str(step.get("if", "")), name
    assert "skip_diagram_browser" not in str(_workflow()["jobs"]["lint"])
    assert "skip_diagram_browser" not in str(_workflow()["jobs"]["type-check"])


def test_the_tests_that_need_the_browser_are_ignored_by_name_and_only_then() -> None:
    pytest_step = _steps()["pytest"]

    assert pytest_step["env"]["SKIP_DIAGRAM_BROWSER"].startswith(
        "${{ github.event_name == 'workflow_dispatch' &&"
    )
    assert "--ignore=tests/eulen/services/test_diagrams.py" in pytest_step["run"]
    assert "if [ \"$SKIP_DIAGRAM_BROWSER\" = 'true' ]" in pytest_step["run"]
    assert "-r s $excluded $SELECTED_TESTS" in pytest_step["run"]


def _guard(selection: str, summary: Path) -> subprocess.CompletedProcess[str]:
    script = _steps()["Diagram browser skipped (scoped dispatch)"]["run"]
    return subprocess.run(
        ["sh", "-c", script],
        env={
            "PATH": "/usr/bin:/bin",
            "SELECTED_TESTS": selection,
            "GITHUB_STEP_SUMMARY": summary.as_posix(),
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX shell on this machine")
def test_the_skip_is_refused_without_a_selection_or_with_the_module_that_needs_the_browser(
    tmp_path: Path,
) -> None:
    summary = tmp_path / "summary.md"

    empty = _guard("", summary)
    named = _guard("tests/eulen/services/test_diagrams.py tests/eulen/test_worker.py", summary)

    assert empty.returncode == 1 and "needs a named test selection" in empty.stdout
    assert named.returncode == 1 and "renders through the diagram browser" in named.stdout
    assert not summary.exists()


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX shell on this machine")
def test_an_allowed_skip_states_what_was_excluded(tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"

    allowed = _guard("tests/eulen/knowledge/ingestion tests/eulen/test_worker.py", summary)

    assert allowed.returncode == 0
    assert "::warning::" in allowed.stdout
    written = summary.read_text(encoding="utf-8")
    assert "Excluded from this run" in written
    assert "test_diagrams.py" in written
    assert "tests/eulen/knowledge/ingestion tests/eulen/test_worker.py" in written


MIGRATED_SECRET = re.compile(
    r"secrets\.((?:INFERENCE|OBJECT_STORAGE|MODEL_GATEWAY)_[A-Z_]+|WEB_SEARCH_API_KEY)\b"
)
"""The values the 2026-10-18 migration moved out of repository-level secrets into `ci`'s, and
the model gateway's credential, which was created there (2026-11-07)."""


def test_the_jobs_that_read_migrated_secrets_name_the_environment_that_holds_them() -> None:
    """The 2026-10-18 migration moved the object-storage, inference and web-search values
    out of repository-level secrets into the `ci` environment's. A job sees an
    environment's secrets only when it names the environment — a run without the
    declaration stops at "Object storage" with every value blank, and a paid evaluation
    calls the provider with an empty key — so every job that reads one declares it, and no
    job names another environment."""
    jobs = _workflow()["jobs"]
    readers = {name for name, job in jobs.items() if MIGRATED_SECRET.search(yaml.safe_dump(job))}

    assert {"test", "stop-evaluation", "calibrate"} <= readers
    assert {name for name in readers if jobs[name].get("environment") != "ci"} == set()
    assert {job.get("environment") for job in jobs.values()} <= {None, "ci"}


REPOSITORY_SCOPE_SECRETS = {
    "R2_CI_ENDPOINT",
    "R2_CI_BUCKET",
    "R2_CI_ACCESS_KEY_ID",
    "R2_CI_SECRET_ACCESS_KEY",
}
"""The four values still at repository scope, readable by a job that names no environment.

They are the reason this check cannot simply be "every secret reader names `ci`": `build`
publishes the distribution from a run a pull request started, and a job reachable by a pull
request may not name the environment (whose deployment policy matches `refs/pull/N/merge`
with no policy that could admit it). Keeping them workable is the price of the isolation, and
the rotation that moves them into `ci` is what retires this set."""


def test_every_secret_read_is_either_repository_scope_or_inside_the_ci_environment() -> None:
    """The environment is the scope boundary for every secret, not only the migrated ones
    (zizmor's `secrets-outside-env`, closed across all six workflows on 2026-10-18). A job
    reads an environment's secrets only by naming it, so a read of anything else by a job
    that names no environment is a read the job was never given — it stops at an empty
    variable, or worse, runs on one.

    The four `R2_CI_*` values are exempt only for the jobs named below, and naming them here
    is the point: a job added to that set is a decision somebody has to make, because each
    one is a job a pull request can reach, and a pull request can reach nothing that names
    `ci` at all."""
    reading_repository_scope: list[str] = []
    outside = []
    for path in sorted(WORKFLOW.parent.glob("*.yml")):
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            read = set(re.findall(r"secrets\.([A-Z0-9_]+)", yaml.safe_dump(job)))
            read -= {"GITHUB_TOKEN"}
            if job.get("environment") == "ci":
                continue
            if read & REPOSITORY_SCOPE_SECRETS:
                reading_repository_scope.append(f"{path.name}:{name}")
            if read - REPOSITORY_SCOPE_SECRETS:
                outside.append(f"{path.name}:{name}")

    assert outside == []
    assert reading_repository_scope == ["ci.yml:build"]


def test_the_image_job_installs_the_ingest_group_and_starts_a_production_api() -> None:
    """The deployed image's dependency set is exercised on every run, not inferred (§27,
    §32.44, D9). The install command is the one `nixpacks.toml` runs when the service asks
    for the group, and the startup is the production lifespan that refuses to serve without
    the OCR engine the group supplies. The job reads no secret, and `build` depends on it."""
    jobs = _workflow()["jobs"]
    job = jobs["image"]
    steps = {step["name"]: step for step in job["steps"] if "name" in step}

    assert job["needs"] == "type-check"
    assert "if" not in job, "no event skips it"
    assert "environment" not in job
    assert "secrets." not in yaml.safe_dump(job)

    install = steps["Install the group the deployed services ask for"]["run"]
    assert "uv sync --frozen --no-dev --group ingest" in install
    assert "--all-groups" not in install

    imports = steps["The group carries the OCR SDK and the parsers, and nothing else"]["run"]
    assert "azure.ai.documentintelligence" in imports
    assert "docling" in imports
    assert "easyocr" in imports and "onnxruntime" in imports

    startup = steps["A production api starts with the group installed"]["run"]
    assert "EULEN_ENV=production" in startup
    assert "eulen.main:create_app" in startup
    assert "http://127.0.0.1:8011/health" in startup
    assert "RequiredExtensionError" in startup

    assert "image" in jobs["build"]["needs"]
    assert "needs.image.result == 'success'" in jobs["build"]["if"]


def test_the_deployed_image_is_built_and_renders_a_pdf_on_every_run() -> None:
    """The suite's PDF tests run on the runner's Python and passed while every PDF export failed
    in production, so the image itself is asked (`tools/image_pdf_check.py`)."""
    jobs = _workflow()["jobs"]
    job = jobs["deployed-image"]
    steps = {step["name"]: step for step in job["steps"] if "name" in step}

    assert "if" not in job, "no event skips it"
    assert "environment" not in job
    assert "secrets." not in yaml.safe_dump(job)
    assert "sha256sum --check" in steps["Install Nixpacks"]["run"]
    assert "NIXPACKS_UV_VERSION=${UV_VERSION}" in steps["Build the image"]["run"]
    assert "UV_PROJECT_ENVIRONMENT=/opt/venv" in steps["Build the image"]["run"]
    render = steps["It renders English and Arabic PDFs"]["run"]
    assert "--entrypoint" not in render, "the image's own, as a service starts"
    assert "python -m tools.image_pdf_check" in render
    assert "deployed-image" in jobs["build"]["needs"]
    assert "needs.deployed-image.result == 'success'" in jobs["build"]["if"]


def test_the_account_email_end_to_end_run_gates_every_build_and_reads_no_secret() -> None:
    """§32.115: the only path to a confirmed address runs end to end on every push and pull
    request, before anything is built, with nothing but what it generates for itself."""
    jobs = _workflow()["jobs"]
    job = jobs["account-email-e2e"]
    steps = {step["name"]: step for step in job["steps"] if "name" in step}

    assert "if" not in job, "no event skips it"
    assert job["needs"] == "type-check"
    assert "environment" not in job
    assert "secrets." not in yaml.safe_dump(job)
    assert "python -m tools.account_email_e2e" in steps["Run the account emails end to end"]["run"]
    assert "account-email-e2e" in jobs["build"]["needs"]
    assert "needs.account-email-e2e.result == 'success'" in jobs["build"]["if"]


_CHECKPOINT = "$/.github/actions/answers-checkpoint"
_PAID = ("INFERENCE_API_KEY", "MODEL_GATEWAY_API_KEY")


def _answer_generation_steps() -> list[dict[str, Any]]:
    return list(_workflow()["jobs"]["answer-generation"]["steps"])


def test_every_paid_answer_generation_step_is_followed_by_a_checkpoint_that_always_runs() -> None:
    """Run 49949083744 answered 115 pairs, then the job's limit cancelled it mid-judgment and
    its one push, gated `!cancelled()` at the very end, never ran: every answer and judgment
    was paid for and lost. Each paid step's output now leaves the runner before the next one
    starts, under `always()`, because a push spends nothing."""
    steps = _answer_generation_steps()
    paid = [i for i, step in enumerate(steps) if any(key in step.get("env", {}) for key in _PAID)]

    assert len(paid) == 5
    for index in paid:
        following = steps[index + 1]
        assert following.get("uses") == _CHECKPOINT, steps[index]["name"]
        assert following["if"] == "${{ always() }}"
    assert steps[-1].get("uses") == _CHECKPOINT
    assert not any("git push" in step.get("run", "") for step in steps)


def test_the_paid_steps_time_out_alone_inside_the_jobs_limit() -> None:
    """A step that outlives its own limit fails alone and the checkpoints after it run; one that
    outlives the job's cancels the job. So every paid step has a limit, and together they leave
    the setup and the checkpoints room under the job's own, which GitHub caps at 360."""
    job = _workflow()["jobs"]["answer-generation"]
    spending = [
        step
        for step in job["steps"]
        if any(key in step.get("env", {}) for key in _PAID)
        or "MODEL_GATEWAY_API_KEY" in yaml.safe_dump(step)
    ]

    assert all("timeout-minutes" in step for step in spending), [s["name"] for s in spending]
    assert sum(step["timeout-minutes"] for step in spending) + 20 <= job["timeout-minutes"] <= 360


def test_the_checkpoint_creates_the_branch_once_and_pushes_only_what_is_new() -> None:
    action = yaml.safe_load(
        (WORKFLOW.parents[1] / "actions" / "answers-checkpoint" / "action.yml").read_text(
            encoding="utf-8"
        )
    )
    (step,) = action["runs"]["steps"]
    script = step["run"]

    assert step["shell"] == "bash"
    assert 'branch="answers-evidence/${GITHUB_RUN_ID}"' in script
    assert 'if [ "$(git branch --show-current)" != "$branch" ]; then git checkout -b' in script
    assert "if git diff --cached --quiet; then" in script
    assert script.rstrip().endswith('git push origin "$branch"')
    assert "${{ inputs.message }}" not in script, "the message reaches the shell as data"
