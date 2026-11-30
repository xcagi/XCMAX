"""Real merge trees and collectors reject missing, stale or narrowed PR scopes."""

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
        "FHD/tests/test_unrelated.py": "raise AssertionError('unrelated test was imported')\n",
        "FHD/config/business_contract_floor.json": json.dumps(
            {"required_tests": {"core": "tests/test_core.py::test_core"}}
        ),
        "FHD/config/ci_test_scopes.json": json.dumps(
            {
                "schema": 1,
                "groups": [
                    {
                        "name": "example",
                        "paths": [
                            "FHD/app/example.py",
                            "FHD/tests/test_example*.py",
                            "FHD/config/business_contract_floor.json",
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
    with pytest.raises(ValueError, match="unmapped PR paths"):
        build_scope(root, git(root, "rev-parse", "HEAD"), head)


def test_missing_pr_manifest_is_not_a_full_run(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    with pytest.raises(ValueError, match="full-suite fallback is forbidden"):
        read_scope(tmp_path)


def run_backend_scope(root, scope, *arguments, expected_exit_code=0):
    env = {
        **os.environ,
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONPATH": os.pathsep.join((str(root / "FHD"), str(FHD))),
        "GITHUB_SHA": scope["source_sha"],
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "BACKEND_SOURCE_SHA": scope["source_sha"],
        "BACKEND_SHARD_TOTAL": "1",
        "BACKEND_SHARD_INDEX": "1",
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
    with pytest.raises(ValueError, match="trusted scope catalog absent from first parent"):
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
    with pytest.raises(ValueError, match="unmapped PR paths: FHD/app/unreviewed.py"):
        build_scope(root, source, head)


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


@pytest.mark.parametrize("problem", ["removed", "skipped-parameter"])
def test_base_floor_node_cannot_disappear_while_its_file_remains(merge_repo, monkeypatch, problem):
    root, _, _ = merge_repo
    git(root, "checkout", "-qb", "remove-contract")
    replacement = (
        "def test_replacement(): assert True\n"
        if problem == "removed"
        else (
            "import pytest\n@pytest.mark.parametrize('value', [False, True])\n"
            "def test_core(value):\n    if value: pytest.skip('missing required parameter')\n"
        )
    )
    (root / "FHD/tests/test_core.py").write_text(replacement)
    (root / "FHD/config/business_contract_floor.json").write_text('{"required_tests": {}}')
    git(root, "add", "FHD/tests/test_core.py", "FHD/config/business_contract_floor.json")
    git(root, "commit", "-qm", "remove required node but retain file")
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")
    git(root, "merge", "--no-ff", "-qm", "merge removal", "remove-contract")
    root, scope, _ = bind_scope((root, head, git(root, "rev-parse", "HEAD")), monkeypatch)
    assert scope["required_backend_nodes"] == ["tests/test_core.py::test_core"]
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
    scope = {"source_sha": source, "lanes": {"mobile": {"tests": selected}}}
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
