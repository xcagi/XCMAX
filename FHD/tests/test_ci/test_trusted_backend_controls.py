"""Real subprocess evidence cannot replace an original security control with a weaker test."""

import json
import os
import shutil
from pathlib import Path

import pytest

from scripts.ci.backend_shards import seal
from scripts.ci.pr_test_scope import build_scope
from scripts.ci.trusted_backend_controls import run_controls, verify_controls
from tests.test_ci.test_pr_test_scope import (
    FHD,
    bind_scope,
    git,
    merge_branch,
    push_event,
    run_backend_scope,
)
from tests.test_ci.test_pr_test_scope import (
    merge_repo as merge_repo,
)


@pytest.fixture
def controls_repo(merge_repo):
    root, _, _ = merge_repo
    catalog = root / "FHD/config/ci_test_scopes.json"
    data = json.loads(catalog.read_text())
    data["mandatory_controls"] = {"backend": ["FHD/tests/test_example.py"]}
    data["groups"][0]["paths"].extend(["FHD/tests/conftest.py", "FHD/pyproject.toml"])
    catalog.write_text(json.dumps(data))
    (root / "FHD/tests/conftest.py").write_text(
        "import pytest\nfrom app.example import pick\n@pytest.fixture\n"
        "def secured_value(): return pick(True)\n"
    )
    (root / "FHD/tests/test_example.py").write_text(
        "def test_pick(secured_value): assert secured_value == 1\n"
    )
    git(root, "add", "FHD/config", "FHD/tests")
    git(root, "commit", "-qm", "main adopts an original security control and fixture")
    return root


def candidate(root, fault):
    git(root, "checkout", "-qb", "candidate-control")
    if fault in {"assertion", "fixture", "skip"}:
        (root / "FHD/app/example.py").write_text("def pick(value): return 0\n")
    else:
        path = root / "FHD/app/example.py"
        path.write_text(path.read_text() + "# legitimate candidate\n")
    if fault == "assertion":
        (root / "FHD/tests/test_example.py").write_text("def test_pick(secured_value): pass\n")
    elif fault == "fixture":
        (root / "FHD/tests/conftest.py").write_text(
            "import pytest\n@pytest.fixture\ndef secured_value(): return 1\n"
        )
    elif fault == "skip":
        (root / "FHD/tests/test_example.py").write_text(
            "import pytest\n@pytest.mark.skip(reason='hidden regression')\n"
            "def test_pick(secured_value): assert secured_value == 1\n"
        )
    elif fault == "module-skip":
        (root / "FHD/tests/test_example.py").write_text(
            "import pytest\npytest.skip('hidden original module', allow_module_level=True)\n"
        )
    elif fault in {"valid", "candidate-failure", "metadata"}:
        (root / "FHD/tests/test_new_candidate.py").write_text(
            f"def test_new_candidate(): assert {fault != 'candidate-failure'}\n"
        )
        if fault == "metadata":
            config = root / "FHD/pyproject.toml"
            config.write_text(
                config.read_text() + '[project]\nname="candidate-product"\nversion="2.0"\n'
            )
            (root / "FHD/app/example.py").write_text(
                "import tomllib\nfrom pathlib import Path\ndef pick(value):\n"
                "    metadata = Path(__file__).resolve().parents[1] / 'pyproject.toml'\n"
                "    assert tomllib.loads(metadata.read_text())['project']['version'] == '2.0'\n"
                "    return 1 if value else 0\n"
            )
    # The candidate cannot remove the independently approved control designation.
    catalog = root / "FHD/config/ci_test_scopes.json"
    data = json.loads(catalog.read_text())
    data["mandatory_controls"] = {"backend": []}
    catalog.write_text(json.dumps(data))
    return merge_branch(root, "candidate-control")


def candidate_evidence(merged, monkeypatch, *, failed=False, total=1, event="pull_request"):
    root, scope, scope_file = bind_scope(merged, monkeypatch)
    if event == "push":
        push_event(root, scope["base_sha"], scope["source_sha"], monkeypatch)
        scope = build_scope(root, scope["source_sha"])
        scope_file.write_text(json.dumps(scope))
    expected = {
        "GITHUB_SHA": scope["source_sha"],
        "BACKEND_SOURCE_SHA": scope["source_sha"],
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    for key, value in {
        **expected,
        "BACKEND_SHARD_TOTAL": str(total),
        "BACKEND_SHARD_INDEX": "1",
        "BACKEND_SHARD_MODE": "full",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(root / "FHD"), str(FHD))))
    monkeypatch.delenv("BACKEND_TIMINGS_FILE", raising=False)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    for index in range(1, total + 1):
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
            expected_exit_code=1 if failed else 0,
            total=total,
            index=index,
        )
        directory = root / f"shards/shard-{index}"
        directory.mkdir(parents=True)
        for mode in ("full", "behavior"):
            (directory / f"{mode}.json").write_text(json.dumps({**evidence, "mode": mode}))
            shutil.copyfile(root / "results.xml", directory / f"{mode}.xml")
            shutil.copyfile(root / "FHD/.coverage", directory / f".coverage.{mode}")
        seal(directory)
    return root, scope, expected, root / "shards/shard-1"


@pytest.mark.parametrize("fault", ["assertion", "fixture", "skip"])
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_original_assertions_and_fixtures_reject_candidate_test_weakening(
    controls_repo, monkeypatch, fault, event
):
    root, scope, expected, directory = candidate_evidence(
        candidate(controls_repo, fault), monkeypatch, event=event
    )
    assert "tests/test_example.py" in scope["trusted_backend_controls"]["tests"]
    originals = {
        name: (root / name).read_bytes()
        for name in (
            "FHD/tests/test_example.py",
            "FHD/tests/conftest.py",
            "FHD/app/example.py",
            "FHD/pyproject.toml",
        )
    }
    assert run_controls(root, directory) == 1
    assert {name: (root / name).read_bytes() for name in originals} == originals
    with pytest.raises(ValueError):
        verify_controls(root / "shards", 1, expected, source_root=root / "FHD")


@pytest.mark.parametrize("fault", ["valid", "candidate-failure", "metadata"])
def test_candidate_and_original_controls_both_have_to_pass(controls_repo, monkeypatch, fault):
    root, scope, expected, directory = candidate_evidence(
        candidate(controls_repo, fault), monkeypatch, failed=fault == "candidate-failure"
    )
    assert run_controls(root, directory) == 0
    candidate_report = json.loads((directory / "full.json").read_text())
    original_report = json.loads((directory / "trusted/full.json").read_text())
    assert "tests/test_new_candidate.py::test_new_candidate" in candidate_report["selected"]
    assert "tests/test_new_candidate.py::test_new_candidate" not in original_report["selected"]
    assert original_report["configuration"]["trusted_control_base_sha"] == scope["base_sha"]
    if fault == "candidate-failure":
        with pytest.raises(ValueError, match="Shard did not successfully finish"):
            verify_controls(root / "shards", 1, expected, source_root=root / "FHD")
    else:
        verify_controls(root / "shards", 1, expected, source_root=root / "FHD")


def test_candidate_module_skip_cannot_be_covered_by_passing_original_controls(
    controls_repo, monkeypatch
):
    root, _, expected, directory = candidate_evidence(
        candidate(controls_repo, "module-skip"), monkeypatch
    )
    assert run_controls(root, directory) == 0
    with pytest.raises(ValueError, match="Mandatory control module skipped"):
        verify_controls(root / "shards", 1, expected, source_root=root / "FHD")


def test_fewer_original_modules_have_exact_execution_and_unassigned_receipts(
    controls_repo, monkeypatch
):
    root, _, expected, _ = candidate_evidence(
        candidate(controls_repo, "valid"), monkeypatch, total=3
    )
    statuses = []
    for index in range(1, 4):
        monkeypatch.setenv("BACKEND_SHARD_INDEX", str(index))
        directory = root / f"shards/shard-{index}"
        assert run_controls(root, directory) == 0
        receipt = json.loads((directory / "trusted/receipt.json").read_text())
        assert receipt["total"] == 3 and receipt["control_total"] == 2
        statuses.append(receipt["status"])
    assert statuses == ["executed", "executed", "not_assigned"]
    verify_controls(root / "shards", 3, expected, source_root=root / "FHD")
    (root / "shards/shard-3/trusted/receipt.json").unlink()
    with pytest.raises(ValueError, match="Missing or foreign original-control receipt"):
        verify_controls(root / "shards", 3, expected, source_root=root / "FHD")


def test_unchanged_original_support_reuses_only_complete_candidate_evidence(
    controls_repo, monkeypatch
):
    root, scope, expected, directory = candidate_evidence(
        candidate(controls_repo, "unchanged"), monkeypatch
    )
    assert scope["trusted_backend_controls"]["reusable"] is True
    monkeypatch.setattr(
        "scripts.ci.trusted_backend_controls.original_controls",
        lambda *_: pytest.fail("identical original support must not be executed twice"),
    )
    assert run_controls(root, directory) == 0
    assert not (directory / "trusted/full.json").exists()
    verify_controls(root / "shards", 1, expected, source_root=root / "FHD")
    (directory / "trusted/receipt.json").unlink()
    with pytest.raises(ValueError, match="Missing or foreign original-control receipt"):
        verify_controls(root / "shards", 1, expected, source_root=root / "FHD")


@pytest.mark.parametrize("fault", ["missing", "base", "source", "report", "skip"])
def test_original_control_evidence_cannot_be_missing_foreign_or_skipped(
    controls_repo, monkeypatch, fault
):
    root, _, expected, directory = candidate_evidence(
        candidate(controls_repo, "valid"), monkeypatch
    )
    assert run_controls(root, directory) == 0
    trusted = directory / "trusted"
    if fault == "missing":
        (trusted / "full.json").unlink()
    elif fault in {"base", "source"}:
        path = trusted / "receipt.json"
        receipt = json.loads(path.read_text())
        receipt["base_sha" if fault == "base" else "BACKEND_SOURCE_SHA"] = "f" * 40
        path.write_text(json.dumps(receipt))
    elif fault == "report":
        (trusted / "full.xml").write_text("<testsuite/>")
    else:
        path = trusted / "full.json"
        report = json.loads(path.read_text())
        node = next(
            node for node in report["reports"] if node.startswith("tests/test_example.py::")
        )
        next(row for row in report["reports"][node] if row["when"] == "call")["outcome"] = "skipped"
        path.write_text(json.dumps(report))
        seal(trusted, ("full",))
    with pytest.raises(ValueError):
        verify_controls(root / "shards", 1, expected, source_root=root / "FHD")


@pytest.mark.parametrize("available", [False, True])
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_postgres_control_is_blocking_in_its_own_execution_environment(
    controls_repo, monkeypatch, available, event
):
    root = controls_repo
    catalog = root / "FHD/config/ci_test_scopes.json"
    data = json.loads(catalog.read_text())
    data["mandatory_controls"]["postgresql"] = ["FHD/tests/test_example.py"]
    catalog.write_text(json.dumps(data))
    (root / "FHD/tests/test_example.py").write_text(
        "import os, pytest\n@pytest.mark.parametrize('database',['sqlite','postgresql'])\n"
        "def test_pick(database,secured_value):\n"
        "    if database == 'postgresql' and not os.environ.get('PG_CONTROL_AVAILABLE'):\n"
        "        pytest.skip('PostgreSQL control unavailable')\n"
        "    assert secured_value == 1\n"
    )
    git(root, "add", "FHD/config", "FHD/tests")
    git(root, "commit", "-qm", "main assigns the original database control")
    root, scope, scope_file = bind_scope(candidate(root, "unchanged"), monkeypatch)
    if event == "push":
        push_event(root, scope["base_sha"], scope["source_sha"], monkeypatch)
        scope = build_scope(root, scope["source_sha"])
        scope_file.write_text(json.dumps(scope))
    for key, value in {
        "GITHUB_SHA": scope["source_sha"],
        "BACKEND_SOURCE_SHA": scope["source_sha"],
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "BACKEND_SHARD_TOTAL": "1",
        "BACKEND_SHARD_INDEX": "1",
        "BACKEND_SHARD_MODE": "full",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(root / "FHD"), str(FHD))))
    monkeypatch.delenv("BACKEND_TIMINGS_FILE", raising=False)
    if available:
        monkeypatch.setenv("PG_CONTROL_AVAILABLE", "1")
        assert run_controls(root, root / "postgres-evidence", "postgresql") == 0
        reports = [
            json.loads((root / "postgres-evidence" / phase / "shard-1/full.json").read_text())
            for phase in ("candidate", "original")
        ]
        assert [report["configuration"]["mandatory_control_lane"] for report in reports] == [
            "postgresql-candidate",
            "postgresql",
        ]
        assert all(report["BACKEND_SOURCE_SHA"] == scope["source_sha"] for report in reports)
        assert all(
            report["configuration"]["mandatory_control_base_sha"] == scope["base_sha"]
            for report in reports
        )
    else:
        monkeypatch.delenv("PG_CONTROL_AVAILABLE", raising=False)
        with pytest.raises(ValueError, match="Every mandatory PostgreSQL control"):
            run_controls(root, root / "postgres-evidence", "postgresql")
