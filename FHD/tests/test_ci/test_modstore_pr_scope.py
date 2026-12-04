"""MODstore consumes the original trusted scope and native Python evidence."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.ci.backend_shards import identity, verify
from scripts.ci.pr_test_scope import (
    MODSTORE,
    build_scope,
    read_scope,
    run_modstore,
    scoped_coverage,
)
from tests.test_ci import test_pr_test_scope as scope_fixtures

git = scope_fixtures.git
merge_branch = scope_fixtures.merge_branch
merge_repo = scope_fixtures.merge_repo


@pytest.fixture
def modstore_repo(merge_repo, monkeypatch):
    root, _, _ = merge_repo
    workspace = root / MODSTORE
    files = {
        "pyproject.toml": (
            '[tool.pytest.ini_options]\ntestpaths=["tests"]\n'
            'markers=["release_gate: original release contracts"]\n'
            '[tool.coverage.run]\nsource=["modman", "modstore_server"]\nbranch=true\n'
            "[tool.coverage.report]\nfail_under=40\n"
        ),
        "modman/__init__.py": "",
        "modstore_server/__init__.py": "",
        "modstore_server/model.py": "def pick(value):\n    return 1 if value else 0\n",
        "tests/conftest.py": "",
        "tests/test_model.py": (
            "import pytest\nfrom modstore_server.model import pick\n"
            "@pytest.mark.release_gate\ndef test_pick():\n    assert pick(True)==1\n"
            "def test_false():\n    assert pick(False)==0\n"
        ),
        "tests/test_unrelated.py": "raise AssertionError('unrelated MODstore suite collected')\n",
    }
    for name, contents in files.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    catalog_path = root / "FHD/config/ci_test_scopes.json"
    catalog = json.loads(catalog_path.read_text())
    catalog["groups"].append(
        {
            "name": "modstore",
            "reason": "original model release and settlement contracts",
            "paths": [f"{MODSTORE}/modstore_server/*", f"{MODSTORE}/pyproject.toml"],
            "modstore": [f"{MODSTORE}/tests/test_model.py"],
        }
    )
    catalog_path.write_text(json.dumps(catalog))
    git(root, "add", ".")
    git(root, "commit", "-qm", "independently reviewed MODstore catalog")
    git(root, "checkout", "-qb", "model-change")
    (workspace / "modstore_server/model.py").write_text(
        files["modstore_server/model.py"] + "# changed\n"
    )
    root, head, source = merge_branch(root, "model-change")
    scope = build_scope(root, source, head)
    filename = root / "scope.json"
    filename.write_text(json.dumps(scope))
    for key, value in {
        "CI_TEST_SCOPE": str(filename),
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_SHA": source,
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "BACKEND_SOURCE_SHA": source,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("BACKEND_TIMINGS_FILE", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    return root, scope


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_modstore_native_scope_preserves_original_contract_and_coverage(
    modstore_repo, monkeypatch, event
):
    root, scope = modstore_repo
    if event == "push":
        scope_fixtures.push_event(root, scope["base_sha"], scope["source_sha"], monkeypatch)
        scope = build_scope(root, scope["source_sha"])
        (root / "scope.json").write_text(json.dumps(scope))
    assert scope["lanes"]["modstore"]["tests"] == ["tests/test_model.py"]
    assert read_scope(root) == scope
    result = run_modstore(root, scope, root / "evidence")
    assert result["measurement"] == scope["measurement"]
    assert all(item["measurement"] == scope["measurement"] for item in result["evidence"])
    assert result["evidence"][0]["outcomes"] == {"passed": 2}
    assert result["coverage"]["full"]["floors"] == {"total": 40}
    assert result["coverage"]["full"]["measured"] == {"total": 100.0}
    assert result["global_coverage"] is False
    assert result["status"] == "passed"
    release = run_modstore(root, scope, root / "release", release=True)
    assert release["measurement"] == scope["measurement"]
    assert release["outcomes"] == {"tests": 1, "failures": 0, "errors": 0, "skipped": 0}
    (root / "evidence/shards/shard-1/full.json").unlink()
    with pytest.raises(ValueError, match="Missing or indirect shard manifest"):
        verify(root / "evidence/shards", 1, "full", identity(), source_root=root / MODSTORE)


@pytest.mark.parametrize("corruption", ["narrow-selection", "wrong-source", "dirty-source"])
def test_modstore_missing_or_foreign_execution_never_writes_success(
    modstore_repo, monkeypatch, corruption
):
    root, scope = modstore_repo
    if corruption == "narrow-selection":
        monkeypatch.setenv("PYTEST_ADDOPTS", "-k nonexistent_selection")
    elif corruption == "wrong-source":
        monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    else:
        (root / MODSTORE / "modstore_server/model.py").write_text("value = 99\n")
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        run_modstore(root, scope, root / "failed-evidence")
    assert not (root / "failed-evidence/summary.json").exists()


def test_modstore_scope_cannot_lower_the_original_coverage_floor(modstore_repo):
    root, _ = modstore_repo
    (root / "scope.json").unlink()
    git(root, "checkout", "-qb", "lower-floor")
    manifest = root / MODSTORE / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace("fail_under=40", "fail_under=0"))
    model = root / MODSTORE / "modstore_server/model.py"
    model.write_text(model.read_text() + "# same PR changes production source\n")
    root, head, source = merge_branch(root, "lower-floor")
    scope = build_scope(root, source, head)
    assert scope["lanes"]["modstore"]["coverage"] == ["modstore_server/model.py"]
    report = root / "coverage.json"
    report.write_text(
        json.dumps(
            {
                "meta": {"branch_coverage": True},
                "files": {
                    "modstore_server/model.py": {
                        "summary": {
                            "covered_lines": 1,
                            "num_statements": 4,
                            "covered_branches": 0,
                            "num_branches": 2,
                        }
                    },
                },
            }
        )
    )
    with pytest.raises(ValueError, match="coverage .* < 40"):
        scoped_coverage(root, scope, "modstore", report)
