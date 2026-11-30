"""Coverage floors cannot be weakened by candidate data or a candidate ADR."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.dev import guard_coverage_floor as guard

PYPROJECT = "FHD/pyproject.toml"
BASELINE = "FHD/metrics/coverage_ratchet_baseline.json"
FLOORS = {
    "backend_lines_floor": 78,
    "backend_branch_floor": 69,
    "behavior_floors": {"lines": 78, "branches": 69},
    "frontend_floors": {"lines": 92, "branches": 81, "functions": 90, "statements": 92},
}
FLOOR_FIELDS = (
    "backend_lines_floor",
    "backend_branch_floor",
    "behavior_floors.lines",
    "behavior_floors.branches",
    "frontend_floors.lines",
    "frontend_floors.branches",
    "frontend_floors.functions",
    "frontend_floors.statements",
)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(root: Path, *paths: str) -> str:
    git(root, "add", "--", *(paths or ("FHD",)))
    git(root, "commit", "-qm", "coverage fixture")
    return git(root, "rev-parse", "HEAD")


def change_floor(root: Path, field: str, value, *, remove=False) -> None:
    path = root / BASELINE
    data = json.loads(path.read_text())
    keys = field.split(".")
    target = data if len(keys) == 1 else data[keys[0]]
    if remove:
        target.pop(keys[-1])
    else:
        target[keys[-1]] = value
    path.write_text(json.dumps(data))


@pytest.fixture
def repository(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Coverage Test")
    git(tmp_path, "config", "user.email", "coverage@example.invalid")
    (tmp_path / BASELINE).parent.mkdir(parents=True)
    (tmp_path / PYPROJECT).write_text("[tool.coverage.report]\nfail_under = 78\n")
    (tmp_path / BASELINE).write_text(json.dumps(FLOORS))
    base = commit(tmp_path)
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "FHD_ROOT", tmp_path / "FHD")
    return tmp_path, base


def test_worktree_mode_preserves_default_head_and_allows_increases(repository):
    root, _ = repository
    assert guard.main([]) == 0
    (root / PYPROJECT).write_text("[tool.coverage.report]\nfail_under = 79.5\n")
    change_floor(root, "behavior_floors.lines", 79.5)
    assert guard.main([]) == 0


def test_candidate_adr_cannot_authorize_lowering(repository):
    root, base = repository
    (root / PYPROJECT).write_text("[tool.coverage.report]\nfail_under = 77\n")
    adr = root / "docs/adr/coverage-waiver.md"
    adr.parent.mkdir(parents=True)
    adr.write_text("Candidate claims its lower floor is approved.\n")
    assert guard.main(["--base", base]) == 1


@pytest.mark.parametrize("field", FLOOR_FIELDS)
def test_each_baseline_floor_is_mandatory_and_cannot_decrease(repository, field):
    root, base = repository
    change_floor(root, field, 1)
    assert guard.main(["--base", base]) == 1
    change_floor(root, field, None, remove=True)
    assert guard.main(["--base", base]) == 2


def test_missing_git_reference_is_blocked(repository):
    assert guard.main(["--base", "no-such-coverage-reference"]) == 2


@pytest.mark.parametrize("bad", [True, -1, 101, float("nan"), float("inf"), "78", None])
def test_invalid_floor_values_block_the_candidate(repository, bad):
    root, base = repository
    change_floor(root, "behavior_floors.lines", bad)
    head = commit(root)
    assert guard.main(["--base", base, "--head", head]) == 2


@pytest.mark.parametrize("side", ["base", "candidate"])
@pytest.mark.parametrize("path_name", [PYPROJECT, BASELINE])
@pytest.mark.parametrize("damage", ["missing-file", "invalid-data", "duplicate-key", "symlink"])
def test_unreadable_or_indirect_baselines_block_both_git_sides(repository, side, path_name, damage):
    root, valid = repository
    path = root / path_name
    content = path.read_text()
    if damage == "missing-file":
        path.unlink()
    elif damage == "invalid-data":
        path.write_text("{unfinished")
    elif damage == "duplicate-key":
        path.write_text(
            json.dumps(FLOORS)[:-1] + ', "backend_lines_floor": 78}'
            if path_name == BASELINE
            else content + "fail_under = 78\n"
        )
    else:
        path.unlink()
        replacement = path.with_name("actual" + path.suffix)
        replacement.write_text(content)
        path.symlink_to(replacement.name)
    damaged = commit(root)
    base, head = (damaged, valid) if side == "base" else (valid, damaged)
    assert guard.main(["--base", base, "--head", head]) == 2


@pytest.mark.parametrize(
    "text",
    [
        "[tool.coverage.report]\nfail_under = true\n",
        "[tool.coverage.report]\nfail_under = nan\n",
        "[tool.coverage.report]\nfail_under = inf\n",
        "[tool.coverage.report]\nfail_under = -1\n",
        "[tool.coverage.report]\nfail_under = 101\n",
        '[tool.coverage.report]\nfail_under = "78"\n',
        "[tool.unrelated]\nfail_under = 78\n",
        "[tool.coverage.report]\nfail_under = 78\nfail_under = 78\n",
        "[tool.coverage.report\nfail_under = 78\n",
    ],
)
def test_toml_requires_the_real_finite_coverage_floor(repository, text):
    root, base = repository
    (root / PYPROJECT).write_text(text)
    head = commit(root)
    assert guard.main(["--base", base, "--head", head]) == 2


def test_unrelated_toml_value_cannot_hide_the_actual_lower_floor(repository):
    root, base = repository
    (root / PYPROJECT).write_text(
        "[tool.unrelated]\nfail_under = 100\n[tool.coverage.report]\nfail_under = 77\n"
    )
    head = commit(root)
    assert guard.main(["--base", base, "--head", head]) == 1


@pytest.mark.parametrize("path", [PYPROJECT, BASELINE])
def test_missing_or_symlink_worktree_file_is_blocked(repository, path):
    root, base = repository
    target = root / path
    content = target.read_text()
    target.unlink()
    assert guard.main(["--base", base]) == 2
    replacement = target.with_name("replacement" + target.suffix)
    replacement.write_text(content)
    target.symlink_to(replacement.name)
    assert guard.main(["--base", base]) == 2


def test_fixed_candidate_sha_ignores_dirty_worktree_and_does_not_execute_candidate(repository):
    root, base = repository
    marker = root / "candidate-executed"
    malicious = root / "FHD/scripts/dev/guard_coverage_floor.py"
    malicious.parent.mkdir(parents=True)
    malicious.write_text(
        "from pathlib import Path\n" + f"Path({str(marker)!r}).touch()\n"
        "raise RuntimeError('candidate must only be read as Git data')\n"
    )
    change_floor(root, "backend_branch_floor", 70)
    head = commit(root)
    (root / PYPROJECT).write_text("broken dirty TOML")
    (root / BASELINE).write_text("broken dirty JSON")
    assert guard.main(["--base", base, "--head", head]) == 0
    assert not marker.exists()


def test_dirty_worktree_cannot_hide_a_lowered_committed_candidate(repository):
    root, base = repository
    change_floor(root, "behavior_floors.branches", 68)
    adr = root / "docs/adr/coverage-waiver.md"
    adr.parent.mkdir(parents=True)
    adr.write_text("This candidate attempts to authorize its own lowering.\n")
    head = commit(root, "FHD", "docs")
    (root / BASELINE).write_text(json.dumps(FLOORS))
    assert guard.main(["--base", base, "--head", head]) == 1


def test_missing_candidate_reference_is_blocked(repository):
    _, base = repository
    assert guard.main(["--base", base, "--head", "f" * 40]) == 2
