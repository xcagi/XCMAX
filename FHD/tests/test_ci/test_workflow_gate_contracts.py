"""Execute the required aggregate gates against success, skip, and failure states."""

import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "path",
    [
        "成都修茈科技有限公司/MODstore_deploy/.github/workflows/ci-backend-python.yml",
        ".github/workflows/modstore-ci-backend-python.yml",
    ],
)
def test_modstore_runs_original_gates_for_every_workflow_event(path):
    workflow = yaml.safe_load((ROOT / path).read_text())
    assert "CI_TEST_SCOPE" not in workflow["env"]
    for event in ("pull_request", "push"):
        assert "FHD/mods_admin/_employees/**" in workflow[True][event]["paths"]
    jobs = workflow["jobs"]
    for name in ("release-gate", "modstore-backend-test", "java-payment-test"):
        assert "if" not in jobs[name] and not jobs[name].get("continue-on-error", False)
    assert "outputs" not in jobs["release-gate"]
    release = next(
        step
        for step in jobs["release-gate"]["steps"]
        if step.get("name") == "Release gate subset (hard)"
    )
    assert "if" not in release
    assert release["run"] == "python -m pytest -m release_gate -q --tb=short"
    backend = jobs["modstore-backend-test"]["steps"]
    coverage = next(
        step
        for step in backend
        if step.get("name", "").startswith("Run tests with coverage")
    )
    assert (
        "if" not in coverage and coverage["env"]["MODSTORE_PY_COVERAGE_FLOOR"] == "40"
    )
    assert coverage["run"].startswith(
        "python -m pytest tests/ -v --cov=modman --cov=modstore_server"
    )
    assert "--cov-fail-under=${MODSTORE_PY_COVERAGE_FLOOR}" in coverage["run"]
    archive = next(
        step
        for step in backend
        if step.get("name") == "Test shared employee archive builds"
    )
    assert "if" not in archive
    assert all(
        "pr_test_scope.py" not in step.get("run", "")
        for job in jobs.values()
        for step in job["steps"]
    )


@pytest.fixture(
    scope="module",
    params=[
        (path, name)
        for path in ("FHD/.github/workflows/ci-cd.yml", ".github/workflows/fhd-ci-cd.yml")
        for name in ("backend-test", "frontend-test")
    ],
)
def gate(request):
    path, name = request.param
    jobs = yaml.safe_load((ROOT / path).read_text())["jobs"]
    job = jobs[name]
    assert job["if"] == "always()"
    return job["steps"][0]["run"]


def run_gate(gate, **changes):
    env = {
        **os.environ,
        "GUARD": "success",
        "SSOT": "success",
        "VALID": "true",
        "SOURCE_SHA": "a" * 40,
        "EXPECTED_SOURCE_SHA": "a" * 40,
        "QUALITY": "success",
        "SHARDS": "success",
        "AGENT_TRANSACTIONS": "success",
        "SHOULD_RUN": "true",
        "SKIP": "false",
        **changes,
    }
    return subprocess.run(["bash", "-c", gate], env=env, capture_output=True).returncode


def test_gate_accepts_complete_execution_or_explicit_irrelevance(gate):
    assert run_gate(gate) == 0
    assert run_gate(gate, SHOULD_RUN="false", SKIP="true", SHARDS="skipped") == 0


@pytest.mark.parametrize(
    "path", ["FHD/.github/workflows/ci-cd.yml", ".github/workflows/fhd-ci-cd.yml"]
)
@pytest.mark.parametrize("state", ["success", "failure", "cancelled", "skipped", "", "unknown"])
@pytest.mark.parametrize("irrelevant", [False, True])
def test_backend_gate_requires_joint_transaction_evidence(path, state, irrelevant):
    jobs = yaml.safe_load((ROOT / path).read_text())["jobs"]
    job = jobs["backend-test"]
    assert "agent-postgres-transactions" in job["needs"]
    prerequisite = job["steps"][0]
    assert (
        prerequisite["env"]["AGENT_TRANSACTIONS"]
        == "${{ needs.agent-postgres-transactions.result }}"
    )
    changes = {"AGENT_TRANSACTIONS": state}
    if irrelevant:
        changes.update(SHOULD_RUN="false", SKIP="true", SHARDS="skipped")
    assert (run_gate(prerequisite["run"], **changes) == 0) == (state == "success")


@pytest.mark.parametrize(
    "path", ["FHD/.github/workflows/ci-cd.yml", ".github/workflows/fhd-ci-cd.yml"]
)
def test_transaction_suite_paths_exist_in_the_tested_tree(path):
    jobs = yaml.safe_load((ROOT / path).read_text())["jobs"]
    commands = "\n".join(
        step.get("run", "") for step in jobs["agent-postgres-transactions"]["steps"]
    )
    paths = set(re.findall(r"(?<![\w/])(tests/[A-Za-z0-9_./-]+\.py)", commands))
    assert paths
    assert {
        "tests/test_application/test_agent_state_snapshot.py",
        "tests/test_application/test_xiaox_lifecycle.py",
        "tests/test_application/test_xiaox_hierarchy_binding.py",
    } <= paths, "the original SQL recovery and hierarchy contracts must execute on PostgreSQL"
    assert not [name for name in sorted(paths) if not (ROOT / "FHD" / name).is_file()]


@pytest.mark.parametrize(
    "path", ["FHD/.github/workflows/ci-cd.yml", ".github/workflows/fhd-ci-cd.yml"]
)
def test_original_controls_are_blocking_and_share_the_candidate_identity(path):
    jobs = yaml.safe_load((ROOT / path).read_text())["jobs"]
    shard = jobs["backend-test-shard"]
    execution = next(
        step for step in shard["steps"] if "trusted_backend_controls.py run" in step.get("run", "")
    )
    command = execution["run"]
    assert command.index("trusted_backend_controls.py run") < command.index(
        "backend_shards.py seal"
    )
    assert not execution.get("continue-on-error", False)
    assert "trusted_backend_controls.py run shard-evidence\n" in command
    aggregate = "\n".join(step.get("run", "") for step in jobs["backend-test"]["steps"])
    assert "backend_shards.py verify shards" in aggregate
    postgres = jobs["agent-postgres-transactions"]
    assert postgres["needs"] == ["guard-temp-scripts"]
    assert not postgres.get("continue-on-error", False)
    assert postgres["env"]["XCAGI_TEST_AGENT_POSTGRES_URL"].startswith("postgresql+")
    checkout = next(
        step for step in postgres["steps"] if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == "${{ github.event_name == 'push' && '0' || '2' }}"
    scope = next(
        step
        for step in postgres["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    )
    assert scope["if"] == "env.CI_TEST_SCOPE != ''"
    assert scope["with"] == {"name": "ci-classification-${{ github.run_attempt }}", "path": "FHD"}
    control = next(
        step
        for step in postgres["steps"]
        if "trusted_backend_controls.py postgresql" in step.get("run", "")
    )
    assert control["if"] == "env.CI_TEST_SCOPE != ''"
    assert (
        control["env"]["BACKEND_SOURCE_SHA"] == "${{ needs.guard-temp-scripts.outputs.source_sha }}"
    )
    assert control["working-directory"] == "FHD"
    assert not control.get("continue-on-error", False)
    assert control["run"].endswith(
        "trusted_backend_controls.py postgresql postgres-control-evidence\n"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"VALID": ""},
        {"VALID": "false"},
        {"SOURCE_SHA": "b" * 40},
        {"SOURCE_SHA": "", "EXPECTED_SOURCE_SHA": ""},
        {"QUALITY": "failure"},
        {"QUALITY": "cancelled"},
        {"QUALITY": "skipped"},
        {"SHARDS": "failure"},
        {"SHARDS": "cancelled"},
        {"SHARDS": "skipped"},
        {"SKIP": ""},
        {"SKIP": "unknown"},
        {"SKIP": "true"},
        {"SHOULD_RUN": "", "SKIP": "true", "SHARDS": "skipped"},
        {"SHOULD_RUN": "unknown", "SKIP": "true", "SHARDS": "skipped"},
        {"SHOULD_RUN": "true", "SKIP": "true", "SHARDS": "skipped"},
        {"SHOULD_RUN": "false", "SKIP": "false"},
        {"SKIP": "true", "SHARDS": "skipped", "QUALITY": "failure"},
    ],
)
def test_gate_rejects_incomplete_or_inconsistent_evidence(gate, changes):
    assert run_gate(gate, **changes) != 0


def test_parallel_work_keeps_cheap_guards_and_publish_dependencies():
    jobs = yaml.safe_load((ROOT / ".github/workflows/fhd-ci-cd.yml").read_text())["jobs"]
    prerequisites = {"guard-temp-scripts"}
    for name in (
        "backend-quality",
        "backend-test-shard",
        "frontend-quality",
        "frontend-test-shard",
        "frontend-e2e",
        "pack-verify",
    ):
        assert set(jobs[name]["needs"]) == prerequisites
    assert set(jobs["container-scan"]["needs"]) == {"guard-temp-scripts", "pack-verify"}
    assert {
        "backend-test",
        "frontend-test",
        "frontend-e2e",
        "security-scan",
        "container-scan",
    } <= set(jobs["docker-build-fhd-api"]["needs"])
    for name in ("backend-test", "frontend-test"):
        assert {"guard-temp-scripts", "ssot-drift-gate"} <= set(jobs[name]["needs"])
        assert not jobs[name].get("continue-on-error", False)
        prerequisite = jobs[name]["steps"][0]
        assert prerequisite["env"]["GUARD"] == "${{ needs.guard-temp-scripts.result }}"
        assert prerequisite["env"]["SSOT"] == "${{ needs.ssot-drift-gate.result }}"
        assert prerequisite["working-directory"] == "."
        assert (
            prerequisite["env"]["EXPECTED_SOURCE_SHA"] == "${{ inputs.release_sha || github.sha }}"
        )


@pytest.mark.parametrize(
    "path", ["FHD/.github/workflows/ci-cd.yml", ".github/workflows/fhd-ci-cd.yml"]
)
def test_pr_and_push_collection_and_aggregation_share_the_original_scope(path):
    workflow = yaml.safe_load((ROOT / path).read_text())
    assert "github.event_name == 'pull_request'" in workflow["env"]["CI_TEST_SCOPE"]
    assert "github.event_name == 'push'" in workflow["env"]["CI_TEST_SCOPE"]
    assert "startsWith(github.ref, 'refs/heads/')" in workflow["env"]["CI_TEST_SCOPE"]
    jobs = workflow["jobs"]
    guard_commands = "\n".join(step.get("run", "") for step in jobs["guard-temp-scripts"]["steps"])
    assert '--scope-report "$CI_TEST_SCOPE"' in guard_commands
    for job in ("backend-test-shard", "backend-test", "frontend-test-shard", "frontend-test"):
        steps = jobs[job]["steps"]
        checkout = next(
            step for step in steps if step.get("uses", "").startswith("actions/checkout@")
        )
        assert checkout["with"]["fetch-depth"] == "${{ github.event_name == 'push' && '0' || '2' }}"
        scope = next(
            step
            for step in steps
            if step.get("name") == "Download the original affected test scope"
        )
        assert scope["if"] == "env.CI_TEST_SCOPE != ''"
        assert scope["with"] == {
            "name": "ci-classification-${{ github.run_attempt }}",
            "path": "FHD",
        }
    global_gate = next(
        step
        for step in jobs["frontend-test"]["steps"]
        if "coverage_ratchet.py" in step.get("run", "")
    )
    assert "env.CI_TEST_SCOPE == ''" in global_gate["if"]
    guard_checkout = next(
        step
        for step in jobs["guard-temp-scripts"]["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    assert (
        guard_checkout["with"]["fetch-depth"] == "${{ github.event_name == 'push' && '0' || '2' }}"
    )


@pytest.mark.parametrize(
    "path",
    ["FHD/.github/workflows/ci-mobile-flutter.yml", ".github/workflows/fhd-ci-mobile-flutter.yml"],
)
def test_both_mobile_platforms_use_the_same_scope_and_keep_builds(path):
    workflow = yaml.safe_load((ROOT / path).read_text())
    assert "github.event_name == 'pull_request'" in workflow["env"]["CI_TEST_SCOPE"]
    assert "github.event_name == 'push'" in workflow["env"]["CI_TEST_SCOPE"]
    assert "startsWith(github.ref, 'refs/heads/')" in workflow["env"]["CI_TEST_SCOPE"]
    jobs = workflow["jobs"]
    for name in ("test-and-apk", "test-and-ios"):
        steps = jobs[name]["steps"]
        checkout = next(
            step for step in steps if step.get("uses", "").startswith("actions/checkout@")
        )
        assert checkout["with"]["fetch-depth"] == "${{ github.event_name == 'push' && '0' || '2' }}"
        binding = next(step for step in steps if "Bind the shared scope" in step.get("name", ""))
        assert binding["if"] == "env.CI_TEST_SCOPE != ''"
        commands = "\n".join(step.get("run", "") for step in steps)
        assert (
            'pr_test_scope.py create --source "$GITHUB_SHA" --head "$PR_HEAD_SHA" --output "$CI_TEST_SCOPE"'
            in commands
        )
        assert 'pr_test_scope.py run-mobile --output "${RUNNER_TEMP}/mobile-scope"' in commands
        assert "flutter test --no-pub" not in commands
        assert "flutter build " in commands
    assert any(step.get("run") == "flutter analyze" for step in jobs["test-and-apk"]["steps"])


@pytest.mark.parametrize("guard", ["GUARD", "SSOT"])
@pytest.mark.parametrize("state", ["failure", "cancelled", "skipped", "", "unknown"])
@pytest.mark.parametrize("irrelevant", [False, True])
def test_parallel_guard_must_pass_even_when_suite_is_irrelevant(gate, guard, state, irrelevant):
    changes = {guard: state}
    if irrelevant:
        changes.update(SHOULD_RUN="false", SKIP="true", SHARDS="skipped")
    assert run_gate(gate, **changes) != 0


@pytest.mark.parametrize(
    "path",
    ["FHD/.github/workflows/browser-runtime.yml", ".github/workflows/fhd-browser-runtime.yml"],
)
@pytest.mark.parametrize(
    "problem", [None, "missing-agent", "missing-computer", "skipped", "failure"]
)
def test_browser_gate_requires_both_real_adapters(tmp_path, path, problem):
    jobs = yaml.safe_load((ROOT / path).read_text())["jobs"]
    step = next(
        step
        for step in jobs["browser-runtime-e2e"]["steps"]
        if step.get("name") == "Reject missing, skipped or failing browser evidence"
    )
    names = [
        "test_form_receipt_upload_and_durable_download",
        "test_context_isolation_between_runs",
        "test_screenshot_masks_embedded_frame_rectangle[agent]",
        "test_screenshot_masks_embedded_frame_rectangle[computer]",
        "test_browser_executes_under_default_tool_worker_resource_limits",
    ]
    if problem and problem.startswith("missing-"):
        names.remove(f"test_screenshot_masks_embedded_frame_rectangle[{problem[8:]}]")
    suite = ET.Element("testsuite")
    for name in names:
        case = ET.SubElement(suite, "testcase", name=name)
        if name.endswith("[computer]") and problem in {"skipped", "failure"}:
            ET.SubElement(case, problem)
    directory = tmp_path / "browser-runtime"
    directory.mkdir()
    ET.ElementTree(suite).write(directory / "results.xml")
    result = subprocess.run(
        [sys.executable, "-c", step["run"]],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
        capture_output=True,
    )
    assert (result.returncode == 0) == (problem is None), result.stderr.decode()
