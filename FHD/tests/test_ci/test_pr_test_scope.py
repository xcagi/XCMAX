"""Real merge/push trees and collectors reject missing, stale or narrowed scopes."""

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.backend_shard_aggregate import aggregate
from scripts.ci.backend_shards import seal, verify
from scripts.ci.pr_test_scope import (
    build_scope,
    mobile_evidence,
    read_scope,
    run_mobile,
    scoped_coverage,
)

FHD = Path(__file__).resolve().parents[2]


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def merge_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Scope test")
    git(root, "config", "user.email", "scope@example.invalid")
    files = {
        "FHD/pyproject.toml": '[tool.pytest.ini_options]\ntestpaths=["tests"]\n[tool.coverage.run]\nsource=["app"]\nbranch=true\n[tool.coverage.report]\nfail_under=78\n',
        "FHD/app/example.py": "def pick(value):\n    return 1 if value else 0\n",
        "FHD/app/__init__.py": "",
        "FHD/scripts/ci/frontend_shards.mjs": "// fixture evidence verifier\n",
        "FHD/tests/test_example.py": "from app.example import pick\ndef test_pick():\n    assert pick(True)==1\n    assert pick(False)==0\n",
        "FHD/tests/test_coverage.py": "from app.example import pick\ndef test_cover():\n    pick(True)\n    pick(False)\n",
        "FHD/tests/test_core.py": "def test_core(): assert True\n",
        "FHD/tests/test_catalog.py": "def test_original(): assert True\n",
        "FHD/tests/test_unrelated.py": "raise AssertionError('unrelated test was imported')\n",
        "FHD/config/business_contract_floor.json": json.dumps(
            {"required_tests": {"core": "tests/test_core.py::test_core"}}
        ),
        "FHD/config/business_contracts.json": json.dumps({"contracts": []}),
        "FHD/config/ci_test_scopes.json": json.dumps(
            {
                "schema": 1,
                "groups": [
                    {
                        "name": "example",
                        "paths": [
                            "FHD/app/example.py",
                            "FHD/tests/test_example*.py",
                            "FHD/tests/test_core.py",
                            "FHD/tests/test_catalog.py",
                            "FHD/config/business_contract_floor.json",
                            "FHD/config/business_contracts.json",
                            "FHD/config/ci_test_scopes.json",
                        ],
                        "backend": ["FHD/tests/test_example*.py"],
                    }
                ],
            }
        ),
        "FHD/metrics/coverage_ratchet_baseline.json": json.dumps(
            {
                "backend_branch_floor": 69,
                "behavior_floors": {"lines": 78, "branches": 69},
                "frontend_floors": {"lines": 92},
            }
        ),
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    git(root, "checkout", "-qb", "feature")
    (root / "FHD/app/example.py").write_text(files["FHD/app/example.py"] + "# changed\n")
    (root / "FHD/tests/test_changed.py").write_text("def test_changed(): assert True\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "feature")
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")
    git(root, "merge", "--no-ff", "-qm", "merge", "feature")
    source = git(root, "rev-parse", "HEAD")
    return root, head, source


def bind_scope(merge_repo, monkeypatch):
    root, head, source = merge_repo
    scope = build_scope(root, source, head)
    filename = root / "scope.json"
    filename.write_text(json.dumps(scope))
    monkeypatch.setenv("CI_TEST_SCOPE", str(filename))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    return root, scope, filename


def test_scope_contains_changed_tests_and_base_business_floor(merge_repo, monkeypatch):
    root, scope, _ = bind_scope(merge_repo, monkeypatch)
    assert read_scope(root) == scope
    assert scope["lanes"]["backend"]["tests"] == [
        "tests/test_changed.py",
        "tests/test_core.py",
        "tests/test_example.py",
    ]
    assert scope["base_sha"] == git(root, "rev-parse", "HEAD^1")
    assert scope["source_tree"] == git(root, "rev-parse", "HEAD^{tree}")
    assert (
        scope["catalog_sha256"]
        == hashlib.sha256(
            subprocess.check_output(
                ["git", "-C", str(root), "show", "HEAD^1:FHD/config/ci_test_scopes.json"]
            )
        ).hexdigest()
    )


def test_backend_cli_exports_the_actual_scoped_partition_count(merge_repo, monkeypatch):
    from scripts.ci import backend_shards

    root, scope, _ = bind_scope(merge_repo, monkeypatch)
    output = root.parent / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(backend_shards, "__file__", str(root / "FHD/scripts/ci/backend_shards.py"))
    monkeypatch.setattr(sys, "argv", ["backend_shards.py", "plan", "--total", "32"])
    backend_shards.main()
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert int(values["total"]) == len(scope["lanes"]["backend"]["tests"]) == 3
    assert json.loads(values["matrix"])["shard"] == [1, 2, 3]


@pytest.mark.parametrize("changed", ["e2e/startup-readiness.spec.ts", "src/types/example.d.ts"])
def test_frontend_scope_keeps_browser_specs_and_declarations_out_of_vitest(
    merge_repo, monkeypatch, changed
):
    root, _, _ = merge_repo
    for name, text in {
        "vitest.config.js": "export default { test: { include: ['tests/**/*.test.ts'], coverage: { exclude: ['src/**/*.d.ts'] } } }",
        "package.json": "{}",
        "package-lock.json": "{}",
        "vitest.polyfill.cjs": "",
        "tests/unit.test.ts": "// native unit test",
    }.items():
        path = root / "FHD/frontend" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    catalog_path = root / "FHD/config/ci_test_scopes.json"
    catalog = json.loads(catalog_path.read_text())
    catalog["groups"].append(
        {
            "name": "frontend",
            "paths": ["FHD/frontend/*"],
            "frontend": ["FHD/frontend/tests/unit.test.ts"],
        }
    )
    catalog_path.write_text(json.dumps(catalog))
    git(root, "add", "FHD")
    git(root, "commit", "-qm", "original frontend native boundaries")
    git(root, "checkout", "-qb", "frontend-boundary")
    path = root / "FHD/frontend" / changed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("throw Error('not executable by Vitest')\n")
    root, head, source = merge_branch(root, "frontend-boundary")
    scope = build_scope(root, source, head)
    assert scope["lanes"]["frontend"] == {"tests": ["tests/unit.test.ts"], "coverage": []}


@pytest.mark.parametrize(
    "corruption",
    ["missing-test", "foreign-source", "wrong-base", "changed-source", "changed-verifier"],
)
def test_scope_rejects_narrowing_foreign_trees_and_dirty_sources(
    merge_repo, monkeypatch, corruption
):
    root, scope, filename = bind_scope(merge_repo, monkeypatch)
    if corruption == "missing-test":
        scope["lanes"]["backend"]["tests"].pop()
    elif corruption == "foreign-source":
        scope["source_sha"] = scope["head_sha"]
    elif corruption == "wrong-base":
        scope["base_sha"] = scope["head_sha"]
    elif corruption == "changed-source":
        (root / "FHD/app/example.py").write_text("changed after planning")
    else:
        (root / "FHD/scripts/ci/frontend_shards.mjs").write_text("changed verifier after planning")
    filename.write_text(json.dumps(scope))
    with pytest.raises(ValueError):
        read_scope(root)


@pytest.mark.parametrize("deleted_test", [False, True])
def test_unknown_path_never_falls_back_to_full_suite(merge_repo, deleted_test):
    root, _, _ = merge_repo
    git(root, "checkout", "-qb", "other")
    if deleted_test:
        git(root, "rm", "FHD/tests/test_changed.py")
    else:
        (root / "unknown.py").write_text("unknown = True\n")
        git(root, "add", "unknown.py")
    git(root, "commit", "-qm", "unknown")
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")
    git(root, "merge", "--no-ff", "-qm", "other merge", "other")
    with pytest.raises(ValueError, match="unmapped changed paths"):
        build_scope(root, git(root, "rev-parse", "HEAD"), head)


def test_missing_pr_manifest_is_not_a_full_run(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    with pytest.raises(ValueError, match="full-suite fallback is forbidden"):
        read_scope(tmp_path)


def push_event(root, before, source, monkeypatch):
    event = {
        "before": before,
        "after": source,
        "ref": "refs/heads/main",
        "repository": {"full_name": "example/scope"},
        "created": False,
        "deleted": False,
        "forced": False,
    }
    event_file = root.parent / "push-event.json"
    event_file.write_text(json.dumps(event))
    for name, value in {
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_SHA": source,
        "GITHUB_REF": event["ref"],
        "GITHUB_REPOSITORY": "example/scope",
    }.items():
        monkeypatch.setenv(name, value)
    return event_file, event


def test_push_before_spans_multiple_commits_and_executes_only_affected_tests(
    merge_repo, monkeypatch
):
    root, head, _ = merge_repo
    before = git(root, "rev-parse", "HEAD^1")
    # A normal branch push can contain several single-parent commits.
    git(root, "checkout", "-q", "feature")
    (root / "FHD/tests/test_changed_second.py").write_text("def test_second(): assert True\n")
    git(root, "add", "FHD/tests/test_changed_second.py")
    git(root, "commit", "-qm", "second commit in the same push")
    source = git(root, "rev-parse", "HEAD")
    event_file, event = push_event(root, before, source, monkeypatch)
    scope = build_scope(root, source)
    assert scope["measurement"] == "push-scope"
    assert scope["base_sha"] == before and scope["base_sha"] != head
    assert {"FHD/app/example.py", "FHD/tests/test_changed_second.py"} <= set(scope["paths"])
    manifest = root / "scope.json"
    manifest.write_text(json.dumps(scope))
    monkeypatch.setenv("CI_TEST_SCOPE", str(manifest))
    assert read_scope(root) == scope
    evidence = run_backend_scope(root, scope)
    assert evidence["configuration"]["scope_measurement"] == "push-scope"
    assert evidence["assigned_files"] == scope["lanes"]["backend"]["tests"]
    assert "tests/test_unrelated.py" not in evidence["assigned_files"]
    event["before"] = head
    event_file.write_text(json.dumps(event))
    with pytest.raises(ValueError, match="actual source/base mapping"):
        read_scope(root)


@pytest.mark.parametrize(
    "fault",
    [
        "missing-event",
        "zero-before",
        "missing-before",
        "foreign-before",
        "after",
        "sha",
        "ref",
        "repository",
        "created",
        "deleted",
        "forced",
        "pr-head",
    ],
)
def test_push_scope_rejects_unproven_event_identity(merge_repo, monkeypatch, fault):
    root, head, source = merge_repo
    before = git(root, "rev-parse", "HEAD^1")
    event_file, event = push_event(root, before, source, monkeypatch)
    if fault == "missing-event":
        monkeypatch.delenv("GITHUB_EVENT_PATH")
    elif fault == "zero-before":
        event["before"] = "0" * 40
    elif fault == "missing-before":
        event["before"] = "f" * 40
    elif fault == "foreign-before":
        event["before"] = git(root, "commit-tree", f"{source}^{{tree}}", "-m", "unrelated root")
    elif fault == "after":
        event["after"] = before
    elif fault == "sha":
        monkeypatch.setenv("GITHUB_SHA", head)
    elif fault == "ref":
        event["ref"] = "refs/heads/another"
    elif fault == "repository":
        event["repository"]["full_name"] = "another/repo"
    elif fault in {"created", "deleted", "forced"}:
        event[fault] = True
    event_file.write_text(json.dumps(event))
    with pytest.raises(ValueError):
        build_scope(root, source, head if fault == "pr-head" else "")


@pytest.mark.parametrize("ref", ["refs/heads/main", ""])
def test_push_missing_manifest_never_falls_back_to_full_suite(tmp_path, monkeypatch, ref):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", ref)
    with pytest.raises(ValueError, match="full-suite fallback is forbidden"):
        read_scope(tmp_path)


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "push"])
def test_explicit_full_events_retain_their_existing_semantics(tmp_path, monkeypatch, event):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REF", "refs/tags/FHD/v1")
    assert read_scope(tmp_path) is None


def test_push_cannot_authorize_a_mapping_added_in_the_same_push(merge_repo, monkeypatch):
    root, _, before = merge_repo
    catalog_path = root / "FHD/config/ci_test_scopes.json"
    catalog = json.loads(catalog_path.read_text())
    catalog["groups"][0]["paths"].append("FHD/app/unreviewed.py")
    catalog_path.write_text(json.dumps(catalog))
    (root / "FHD/app/unreviewed.py").write_text("value = 1\n")
    git(root, "add", "FHD")
    git(root, "commit", "-qm", "mapping and product in same push")
    source = git(root, "rev-parse", "HEAD")
    push_event(root, before, source, monkeypatch)
    with pytest.raises(ValueError, match="unmapped changed paths: FHD/app/unreviewed.py"):
        build_scope(root, source)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_scope_preserves_all_original_required_scenario_tests(merge_repo, monkeypatch, event):
    root, _, _ = merge_repo
    contracts = root / "FHD/config/business_contracts.json"
    contracts.write_text(
        json.dumps(
            {
                "contracts": [
                    {"scenario_id": "core", "tests": ["tests/test_coverage.py::test_cover"]}
                ]
            }
        )
    )
    git(root, "add", "FHD/config/business_contracts.json")
    git(root, "commit", "-qm", "original required scenario has another test")
    before = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-qb", "narrow-contract")
    contracts.write_text(json.dumps({"contracts": []}))
    root, head, source = merge_branch(root, "narrow-contract")
    if event == "push":
        push_event(root, before, source, monkeypatch)
    scope = build_scope(root, source, head if event == "pull_request" else "")
    assert scope["required_backend_nodes"] == [
        "tests/test_core.py::test_core",
        "tests/test_coverage.py::test_cover",
    ]
    assert "tests/test_coverage.py" in scope["lanes"]["backend"]["tests"]
    assert "FHD/config/business_contracts.json" in scope["source_files"]


def run_backend_scope(root, scope, *arguments, expected_exit_code=0, total=1, index=1):
    env = {
        **os.environ,
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONPATH": os.pathsep.join((str(root / "FHD"), str(FHD))),
        "GITHUB_SHA": scope["source_sha"],
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "BACKEND_SOURCE_SHA": scope["source_sha"],
        "BACKEND_SHARD_TOTAL": str(total),
        "BACKEND_SHARD_INDEX": str(index),
        "BACKEND_SHARD_MODE": "full",
        "BACKEND_SHARD_MANIFEST": str(root / "execution.json"),
    }
    env.pop("BACKEND_TIMINGS_FILE", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests",
            "-q",
            "-p",
            "scripts.ci.backend_shards",
            *arguments,
        ],
        cwd=root / "FHD",
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == expected_exit_code, result.stdout + result.stderr
    return json.loads((root / "execution.json").read_text())


def merge_branch(root, branch):
    git(root, "add", ".")
    git(root, "commit", "-qm", branch)
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")
    git(root, "merge", "--no-ff", "-qm", "merge " + branch, branch)
    return root, head, git(root, "rev-parse", "HEAD")


def test_source_catalog_cannot_replace_security_assertions_with_coverage(merge_repo, monkeypatch):
    root, _, _ = merge_repo
    git(root, "checkout", "-qb", "remap-security-test")
    (root / "FHD/app/example.py").write_text("def pick(value):\n    return 0 if value else 1\n")
    catalog_path = root / "FHD/config/ci_test_scopes.json"
    catalog = json.loads(catalog_path.read_text())
    catalog["groups"][0]["backend"] = ["FHD/tests/test_coverage.py"]
    catalog_path.write_text(json.dumps(catalog))
    root, scope, _ = bind_scope(merge_branch(root, "remap-security-test"), monkeypatch)
    # The original assertion detects the regression. The replacement calls both
    # branches without checking their results, so coverage alone cannot detect it.
    original = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_example.py", "-q"],
        cwd=root / "FHD",
        env={
            **os.environ,
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTHONPATH": str(root / "FHD"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert original.returncode == 1, original.stdout + original.stderr
    assert "FAILED tests/test_example.py::test_pick" in original.stdout
    evidence = run_backend_scope(
        root,
        scope,
        "-p",
        "pytest_cov.plugin",
        "--cov",
        "--cov-branch",
        "--cov-report=term-missing",
        expected_exit_code=1,
    )
    assert evidence["assigned_files"] == ["tests/test_core.py", "tests/test_example.py"]


def test_source_catalog_cannot_bootstrap_its_own_trust(merge_repo):
    root, _, _ = merge_repo
    catalog_path = root / "FHD/config/ci_test_scopes.json"
    catalog = catalog_path.read_bytes()
    git(root, "rm", "FHD/config/ci_test_scopes.json")
    git(root, "commit", "-qm", "base predates trusted scope catalog")
    git(root, "checkout", "-qb", "introduce-scope-catalog")
    catalog_path.write_bytes(catalog)
    root, head, source = merge_branch(root, "introduce-scope-catalog")
    with pytest.raises(ValueError, match="trusted scope catalog absent from base"):
        build_scope(root, source, head)


@pytest.mark.parametrize("remap", [False, True])
def test_deleted_base_selected_test_never_disappears_from_scope(merge_repo, remap):
    root, _, _ = merge_repo
    git(root, "checkout", "-qb", "delete-selected-test")
    git(root, "rm", "FHD/tests/test_example.py")
    if remap:
        catalog_path = root / "FHD/config/ci_test_scopes.json"
        catalog = json.loads(catalog_path.read_text())
        catalog["groups"][0]["backend"] = ["FHD/tests/test_coverage.py"]
        catalog_path.write_text(json.dumps(catalog))
    root, head, source = merge_branch(root, "delete-selected-test")
    with pytest.raises(ValueError, match="missing trusted base tests: FHD/tests/test_example.py"):
        build_scope(root, source, head)


def test_source_catalog_cannot_authorize_an_unmapped_production_path(merge_repo):
    root, _, _ = merge_repo
    git(root, "checkout", "-qb", "self-map-new-source")
    catalog_path = root / "FHD/config/ci_test_scopes.json"
    catalog = json.loads(catalog_path.read_text())
    catalog["groups"][0]["paths"].append("FHD/app/unreviewed.py")
    catalog_path.write_text(json.dumps(catalog))
    (root / "FHD/app/unreviewed.py").write_text("value = 1\n")
    root, head, source = merge_branch(root, "self-map-new-source")
    with pytest.raises(ValueError, match="unmapped changed paths: FHD/app/unreviewed.py"):
        build_scope(root, source, head)


def _install_reviewed_catalog(root):
    raw = (FHD / "config/ci_test_scopes.json").read_bytes()
    (root / "FHD/config/ci_test_scopes.json").write_bytes(raw)
    # Keep the actual original controls when the real catalog requires them.
    for names in json.loads(raw).get("mandatory_controls", {}).values():
        for name in names:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((FHD.parent / name).read_bytes())


def test_reviewed_dependency_and_execution_graph_mappings_select_existing_consumers(merge_repo):
    root, _, _ = merge_repo
    changes = {
        "app/application/workflow/dependency_contracts.py": "tests/application/test_plan_graph_execution_contract.py",
        "app/application/workflow/ports/__init__.py": "tests/test_di/test_workflow_composition.py",
        "app/application/workflow/ready_batch_optimizer.py": "tests/test_application/test_workflow_parallel.py",
        "app/application/workflow/resource_policy.py": "tests/test_application/test_workflow_parallel.py",
        "app/application/workflow/workflow_types.py": "tests/test_application/test_workflow_state_schema.py",
        "app/infrastructure/workflow/langgraph_runtime.py": "tests/test_application/test_workflow_conditional_edges.py",
        "frontend/src/components/employeeWorkspace/EmployeeWorkspaceLoopConsole.vue": "frontend/src/components/employeeWorkspace/EmployeeWorkspaceLoopConsole.test.ts",
        "frontend/src/components/employeeWorkspace/TaskExecutionGraph.vue": "frontend/src/components/employeeWorkspace/TaskExecutionGraph.test.ts",
        "frontend/src/components/employeeWorkspace/executionGraph.ts": "frontend/src/components/employeeWorkspace/executionGraph.test.ts",
        "frontend/src/utils/agentRunTraceToMermaid.ts": "frontend/src/utils/agentRunTraceToMermaid.test.ts",
    }
    # The real catalog is approved on the first parent, before production changes.
    for name in set(changes.values()):
        assert (FHD / name).is_file(), "required consumers must exist on this governance branch"
        target = root / "FHD" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "// existing consumer\n" if name.endswith(".ts") else "# existing consumer\n"
        )
    for name in ("vitest.config.js", "package.json", "package-lock.json", "vitest.polyfill.cjs"):
        (root / "FHD/frontend" / name).write_text("{}\n")
    _install_reviewed_catalog(root)
    git(root, "add", "FHD/config/ci_test_scopes.json", "FHD/tests", "FHD/frontend")
    git(root, "commit", "-qm", "independently reviewed dependency scope")
    git(root, "checkout", "-qb", "dependency-consumer-change")
    for name in changes:
        target = root / "FHD" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("changed production source\n")
    root, head, source = merge_branch(root, "dependency-consumer-change")
    scope = build_scope(root, source, head)
    for name, consumer in changes.items():
        frontend = name.startswith("frontend/")
        group = "task-workspace" if frontend else "plan-graph-failure-continuity"
        assert scope["paths"]["FHD/" + name] == [group]
        lane = "frontend" if frontend else "backend"
        assert consumer.removeprefix("frontend/") in scope["lanes"][lane]["tests"]


@pytest.mark.parametrize(
    ("changed", "group"),
    [
        ("FHD/app/infrastructure/workflow/checkpoint_bridge.py", "plan-graph-failure-continuity"),
        ("FHD/app/domain/task_lifecycle/execution_migration.py", "agent-runtime"),
        ("FHD/app/infrastructure/xiaox/plan_migrations.py", "agent-runtime"),
    ],
)
def test_reviewed_checkpoint_scope_preserves_recovery_and_migration_consumers(
    merge_repo, changed, group
):
    root, _, _ = merge_repo
    checkpoint = {
        "tests/test_infrastructure/test_checkpoint_bridge.py",
        "tests/test_application/test_workflow_checkpoint.py",
        "tests/test_application/test_workflow_checkpoint_db.py",
        "tests/test_application/test_native_task_recovery.py",
        "tests/test_application/test_native_task_recovery_receipts.py",
    }
    assert all((FHD / name).is_file() for name in checkpoint)
    checkpoint |= {
        "tests/test_infrastructure/test_checkpoint_reference_validation.py",
        "tests/test_application/test_xiaox_plan_migrations.py",
        "tests/test_application/test_xiaox_migration_storage.py",
    }
    migrations = {
        "tests/test_domain/test_execution_migration.py",
        "tests/test_domain/test_hierarchy_forward_repair.py",
        "tests/test_infrastructure/test_checkpoint_reference_validation.py",
        "tests/test_infrastructure/test_xiaox_receipt_definite_failure.py",
        "tests/test_application/test_xiaox_plan_migrations.py",
        "tests/test_application/test_xiaox_migration_storage.py",
        "tests/test_application/test_xiaox_migration_receipts.py",
        "tests/test_application/test_xiaox_forward_repair.py",
    }
    # Model a later source-only change after reviewed mappings and tests land.
    # These inert files prove selection, never claim execution of business tests.
    for name in checkpoint | migrations:
        target = root / "FHD" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# scope selection fixture\n")
    _install_reviewed_catalog(root)
    git(root, "add", "FHD/config/ci_test_scopes.json", "FHD/tests")
    git(root, "commit", "-qm", "reviewed continuity scope and consumer inventory")
    git(root, "checkout", "-qb", "continuity-source-change")
    target = root / changed
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# changed continuity source\n")
    root, head, source = merge_branch(root, "continuity-source-change")
    scope = build_scope(root, source, head)
    expected = checkpoint if group == "plan-graph-failure-continuity" else migrations
    assert scope["paths"] == {changed: [group]}
    assert expected <= set(scope["lanes"]["backend"]["tests"])
    assert "tests/test_core.py::test_core" in scope["required_backend_nodes"]


def test_actual_backend_collector_runs_exact_scope_without_importing_unrelated_test(
    merge_repo, monkeypatch
):
    root, scope, _ = bind_scope(merge_repo, monkeypatch)
    evidence = run_backend_scope(root, scope)
    assert evidence["assigned_files"] == scope["lanes"]["backend"]["tests"]
    assert len(evidence["selected"]) == 3
    assert evidence["configuration"]["pr_scope_sha256"]


def test_real_backend_scope_aggregate_checks_changed_source_without_global_ratchet(
    merge_repo, monkeypatch
):
    root, scope, _ = bind_scope(merge_repo, monkeypatch)
    evidence = run_backend_scope(
        root,
        scope,
        "-p",
        "pytest_cov.plugin",
        "--cov",
        "--cov-branch",
        "--cov-fail-under=0",
        "--cov-report=",
        f"--junitxml={root / 'results.xml'}",
    )
    directory = root / "shards/shard-1"
    directory.mkdir(parents=True)
    for mode in ("full", "behavior"):
        (directory / f"{mode}.json").write_text(json.dumps({**evidence, "mode": mode}))
        shutil.copyfile(root / "results.xml", directory / f"{mode}.xml")
        shutil.copyfile(root / "FHD/.coverage", directory / f".coverage.{mode}")
    seal(directory)
    monkeypatch.chdir(root / "FHD")
    for key in ("GITHUB_SHA", "BACKEND_SOURCE_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        monkeypatch.setenv(key, evidence[key])
    monkeypatch.setenv("BACKEND_SHARD_TOTAL", "1")
    monkeypatch.delenv("BACKEND_TIMINGS_FILE", raising=False)
    aggregate(root / "shards")
    for mode in ("full", "behavior"):
        measured = json.loads(Path(f"scoped-coverage-{mode}.json").read_text())
        assert measured["status"] == "passed" and measured["global_coverage"] is False
        assert measured["files"] == ["app/example.py"]
    timings = json.loads(Path("backend-aggregate-timings.json").read_text())
    assert timings["status"] == "success"
    assert all(not stage["name"].startswith("ratchet-") for stage in timings["stages"])
    assert not Path("metrics/coverage-history.jsonl").exists()


@pytest.mark.parametrize("origin", ["floor", "catalog"])
@pytest.mark.parametrize("problem", ["removed", "skipped-parameter", "deleted-file"])
def test_base_floor_node_cannot_disappear_while_its_file_remains(
    merge_repo, monkeypatch, problem, origin
):
    root, _, _ = merge_repo
    node = "tests/test_core.py::test_core"
    if origin == "catalog":
        node = "tests/test_catalog.py::test_original"
        (root / "FHD/config/business_contracts.json").write_text(
            json.dumps({"contracts": [{"scenario_id": "core", "tests": [node]}]})
        )
        git(root, "add", "FHD/config/business_contracts.json")
        git(root, "commit", "-qm", "main catalog requires an additional control")
    git(root, "checkout", "-qb", "remove-contract")
    filename, test = node.split("::")
    replacement = (
        "def test_replacement(): assert True\n"
        if problem == "removed"
        else (
            "import pytest\n@pytest.mark.parametrize('value', [False, True])\n"
            f"def {test}(value):\n    if value: pytest.skip('missing required parameter')\n"
        )
    )
    if problem == "deleted-file":
        git(root, "rm", "FHD/" + filename)
    else:
        (root / "FHD" / filename).write_text(replacement)
    (root / "FHD/config/business_contract_floor.json").write_text('{"required_tests": {}}')
    (root / "FHD/config/business_contracts.json").write_text('{"contracts": []}')
    git(root, "add", "FHD/tests", "FHD/config")
    git(root, "commit", "-qm", "remove required node but retain file")
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")
    git(root, "merge", "--no-ff", "-qm", "merge removal", "remove-contract")
    merged = root, head, git(root, "rev-parse", "HEAD")
    if problem == "deleted-file":
        with pytest.raises(ValueError, match="missing required business contract"):
            build_scope(root, merged[2], head)
        return
    root, scope, _ = bind_scope(merged, monkeypatch)
    assert node in scope["required_backend_nodes"]
    assert "tests/test_core.py::test_core" in scope["required_backend_nodes"]
    evidence = run_backend_scope(root, scope)
    directory = root / "shards/shard-1"
    directory.mkdir(parents=True)
    for mode in ("full", "behavior"):
        (directory / f"{mode}.json").write_text(json.dumps({**evidence, "mode": mode}))
        (directory / f"{mode}.xml").write_text("<testsuite/>")
        (directory / f".coverage.{mode}").write_bytes(b"coverage-test")
    seal(directory)
    expected = {
        key: evidence[key]
        for key in ("GITHUB_SHA", "BACKEND_SOURCE_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
    }
    monkeypatch.delenv("BACKEND_TIMINGS_FILE", raising=False)
    with pytest.raises(ValueError, match="Required base/source business test did not pass"):
        verify(root / "shards", 1, "full", expected, source_root=root / "FHD")


def test_scoped_coverage_preserves_numeric_floors_and_never_writes_global_history(merge_repo):
    root, head, source = merge_repo
    scope = build_scope(root, source, head)
    report = root / "coverage.json"
    raw = {
        "files": {
            "app/example.py": {
                "summary": {
                    "covered_lines": 3,
                    "num_statements": 3,
                    "covered_branches": 2,
                    "num_branches": 2,
                }
            }
        }
    }
    report.write_text(json.dumps(raw))
    measured = scoped_coverage(root, scope, "backend", report)
    assert measured["status"] == "passed" and measured["global_coverage"] is False
    raw["files"]["app/example.py"]["summary"]["covered_branches"] = 0
    report.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="coverage"):
        scoped_coverage(root, scope, "backend", report)
    assert not (root / "FHD/metrics/coverage-history.jsonl").exists()


@pytest.fixture
def mobile_machine_events(tmp_path):
    filename = tmp_path / "test/example_test.dart"
    return [
        {"type": "start", "protocolVersion": "0.1.1"},
        {"type": "allSuites", "count": 1},
        {"type": "suite", "suite": {"id": 1, "path": str(filename)}},
        {"type": "group", "group": {"id": 1, "suiteID": 1, "parentID": None, "testCount": 1}},
        {"type": "testStart", "test": {"id": 1, "name": "works", "suiteID": 1, "groupIDs": [1]}},
        {"type": "testDone", "testID": 1, "result": "success", "hidden": False, "skipped": False},
        {"type": "done", "success": True},
    ]


@pytest.mark.parametrize("with_daemon", [False, True])
def test_mobile_machine_evidence_rejects_missing_tests_and_late_errors(
    tmp_path, mobile_machine_events, with_daemon
):
    def validate(events):
        if with_daemon:
            # Captured from Flutter 3.44.7 Linux/macOS --machine output.
            events = [
                events[0],
                [{"event": "test.startedProcess", "params": {"vmServiceUri": None}}],
                *events[1:],
            ]
        return mobile_evidence(events, ["test/example_test.dart"], tmp_path)

    events = mobile_machine_events
    assert validate(events)["tests"] == 1
    for bad in (
        events[:-1],
        events[:5] + events[6:],
        events[:-1] + [{"type": "error"}, events[-1]],
        events + [{"type": "error"}],
        events[:-1] + [{"type": "done", "success": False}],
    ):
        with pytest.raises(ValueError):
            validate(bad)
    foreign = copy.deepcopy(events)
    foreign[2]["suite"]["path"] = str(tmp_path / "test/foreign_test.dart")
    with pytest.raises(ValueError):
        validate(foreign)
    omitted = copy.deepcopy(events)
    omitted[3]["group"]["testCount"] = 2
    with pytest.raises(ValueError, match="every collected test"):
        validate(omitted)
    skipped = copy.deepcopy(events)
    skipped[5]["skipped"] = True
    with pytest.raises(ValueError, match="skipped"):
        validate(skipped)
    relative = copy.deepcopy(events)
    relative[2]["suite"]["path"] = "test/example_test.dart"
    assert validate(relative)["files"] == ["test/example_test.dart"]


@pytest.mark.parametrize(
    "notification",
    [
        [],
        [None],
        [{"event": "test.unknown", "params": {"vmServiceUri": None}}],
        [{"event": "test.startedProcess"}],
        [{"event": "test.startedProcess", "params": {}}],
        [{"event": "test.startedProcess", "params": {"vmServiceUri": "unexpected"}}],
        [{"event": "test.startedProcess", "params": {"vmServiceUri": None}, "type": "error"}],
        [{"type": "error", "error": "nested test error"}],
        [{"event": "test.startedProcess", "params": {"vmServiceUri": None}}, {"type": "error"}],
    ],
)
def test_mobile_evidence_rejects_unknown_error_and_incomplete_daemon_arrays(
    tmp_path, mobile_machine_events, notification
):
    events = [mobile_machine_events[0], notification, *mobile_machine_events[1:]]
    with pytest.raises(ValueError, match="daemon notification"):
        mobile_evidence(events, ["test/example_test.dart"], tmp_path)


@pytest.mark.parametrize("before_start", [False, True])
def test_mobile_daemon_notification_cannot_replace_reporter_boundaries(
    tmp_path, mobile_machine_events, before_start
):
    notification = [{"event": "test.startedProcess", "params": {"vmServiceUri": None}}]
    events = (
        [notification, *mobile_machine_events]
        if before_start
        else [*mobile_machine_events, notification]
    )
    with pytest.raises(ValueError, match="start and finish"):
        mobile_evidence(events, ["test/example_test.dart"], tmp_path)


def test_mobile_machine_evidence_accepts_flutter_process_notifications(
    tmp_path, mobile_machine_events
):
    notification = [{"event": "test.startedProcess", "params": {"vmServiceUri": None}}]
    events = mobile_machine_events
    messages = [
        {
            "type": "print",
            "testID": 1,
            "messageType": "print",
            "message": message,
        }
        for message in (json.dumps(notification), '{"type":"error","testID":1}')
    ]
    result = mobile_evidence(
        [*events[:2], notification, *events[2:-1], *messages, events[-1]],
        ["test/example_test.dart"],
        tmp_path,
    )
    assert result == mobile_evidence(events, ["test/example_test.dart"], tmp_path)


@pytest.mark.parametrize(
    "record",
    [
        [],
        [None],
        [{"type": "error"}],
        [{"event": "test.failedProcess", "params": {"vmServiceUri": None}}],
        [{"event": "test.startedProcess", "params": {}}],
        [{"event": "test.startedProcess", "params": {"vmServiceUri": 7}}],
        [
            {
                "event": "test.startedProcess",
                "params": {"vmServiceUri": "http://127.0.0.1:8181/fixture/"},
            }
        ],
        [{"event": "test.startedProcess", "params": {"vmServiceUri": None}, "type": "error"}],
        [{"event": "test.startedProcess", "params": {"vmServiceUri": None}}, {"type": "error"}],
        {"event": "test.startedProcess", "params": {"vmServiceUri": None}},
        {"type": "unrecognized"},
        {"type": "start", "protocolVersion": "99.0.0"},
        {"type": "start"},
        None,
        "not a reporter event",
    ],
)
def test_mobile_machine_evidence_rejects_unknown_envelopes(tmp_path, mobile_machine_events, record):
    with pytest.raises(ValueError, match="unknown mobile"):
        mobile_evidence(
            [*mobile_machine_events[:-1], record, mobile_machine_events[-1]],
            ["test/example_test.dart"],
            tmp_path,
        )


@pytest.mark.parametrize("outcome", ["success", "flutter_failure", "late_error", "missing_test"])
def test_mobile_runner_preserves_raw_events_and_real_failures(
    tmp_path, monkeypatch, mobile_machine_events, outcome
):
    source = "a" * 40
    for name, value in {
        "GITHUB_SHA": source,
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
    }.items():
        monkeypatch.setenv(name, value)
    selected = ["test/example_test.dart"]
    events = mobile_machine_events
    events[2]["suite"]["path"] = selected[0]
    events.insert(2, [{"event": "test.startedProcess", "params": {"vmServiceUri": None}}])
    if outcome == "late_error":
        events.insert(-1, {"type": "error", "testID": 1})
    elif outcome == "missing_test":
        events = [
            event for event in events if not isinstance(event, dict) or event["type"] != "testDone"
        ]
    raw = "\n".join(json.dumps(event) for event in events) + "\n"

    def flutter(command, *, cwd, stdout, check):
        assert command == ["flutter", "test", "--no-pub", "--machine", *selected]
        assert cwd == tmp_path / "FHD/mobile-flutter-poc" and check is True
        stdout.write(raw)
        if outcome == "flutter_failure":
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("scripts.ci.pr_test_scope.subprocess.run", flutter)
    scope = {
        "measurement": "pr-scope",
        "source_sha": source,
        "lanes": {"mobile": {"tests": selected}},
    }
    output = tmp_path / "evidence"
    if outcome == "success":
        summary = run_mobile(tmp_path, scope, output)
        assert summary["status"] == "passed" and summary["tests"] == 1
        assert summary["files"] == selected
        assert summary["events_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
        assert json.loads((output / "summary.json").read_text()) == summary
    else:
        failure = subprocess.CalledProcessError if outcome == "flutter_failure" else ValueError
        with pytest.raises(failure):
            run_mobile(tmp_path, scope, output)
        assert not (output / "summary.json").exists()
    assert (output / "events.jsonl").read_text() == raw


@pytest.mark.parametrize("key", ["GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"])
def test_mobile_scope_refuses_missing_execution_identity(tmp_path, monkeypatch, key):
    for name, value in {
        "GITHUB_SHA": "a" * 40,
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(key)
    with pytest.raises(ValueError, match="exact source, run and attempt"):
        run_mobile(
            tmp_path,
            {"source_sha": "a" * 40, "lanes": {"mobile": {"tests": []}}},
            tmp_path / "evidence",
        )


def test_business_catalog_nodes_keep_both_parents_and_new_floor(merge_repo, monkeypatch):
    root, _, _ = merge_repo
    catalog = root / "FHD/config/business_contracts.json"
    catalog.write_text(
        json.dumps(
            {
                "contracts": [
                    {"scenario_id": "core", "tests": ["tests/test_catalog.py::test_original"]}
                ]
            }
        )
    )
    git(root, "add", "FHD/config/business_contracts.json")
    git(root, "commit", "-qm", "main requires the additional business control")
    git(root, "checkout", "-qb", "expand-contract")
    catalog.write_text(
        json.dumps(
            {
                "contracts": [
                    {"scenario_id": "core", "tests": ["tests/test_coverage.py::test_cover"]}
                ]
            }
        )
    )
    floor = root / "FHD/config/business_contract_floor.json"
    floor.write_text(
        json.dumps(
            {
                "required_tests": {
                    "core": "tests/test_core.py::test_core",
                    "new": "tests/test_changed.py::test_changed",
                }
            }
        )
    )
    root, scope, _ = bind_scope(merge_branch(root, "expand-contract"), monkeypatch)
    assert set(scope["required_backend_nodes"]) == {
        "tests/test_core.py::test_core",
        "tests/test_catalog.py::test_original",
        "tests/test_coverage.py::test_cover",
        "tests/test_changed.py::test_changed",
    }
    assert "FHD/config/business_contracts.json" in scope["source_files"]
    evidence = run_backend_scope(root, scope)
    assert set(scope["required_backend_nodes"]) <= set(evidence["selected"])
    assert "tests/test_unrelated.py" not in evidence["assigned_files"]
