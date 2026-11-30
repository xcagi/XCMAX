"""Real Git regressions for preserving work during automatic workspace cleanup."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.domain.app_pure.git_workspace_manager import GitWorkspaceManager


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    for name in ("XCMAX_RELAY_WORKSPACE_ROOT", "DEVFLEET_WORKSPACE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    repo, worktree = tmp_path / "repo", tmp_path / "worker"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Workspace test")
    _git(repo, "config", "user.email", "workspace-test@example.invalid")
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "worktree", "add", "-b", "worker", str(worktree))
    return GitWorkspaceManager("test", "test"), repo, worktree


@pytest.mark.parametrize("change", ["tracked", "staged", "untracked"])
def test_cleanup_keeps_uncommitted_work(workspace, change, caplog):
    manager, repo, worktree = workspace
    name = "new-result.txt" if change == "untracked" else "tracked.txt"
    result = worktree / name
    result.write_text("other worker's result\n", encoding="utf-8")
    if change == "staged":
        _git(worktree, "add", name)
    before_status = _git(worktree, "status", "--porcelain")

    manager.remove_worktree(str(repo), str(worktree))

    assert result.read_text(encoding="utf-8") == "other worker's result\n"
    assert _git(worktree, "status", "--porcelain") == before_status
    assert str(worktree) in _git(repo, "worktree", "list", "--porcelain")
    assert str(worktree) in caplog.text


def test_cleanup_keeps_work_arriving_after_push(workspace, tmp_path, monkeypatch, caplog):
    manager, repo, worktree = workspace
    remote = tmp_path / "remote.git"
    _git(repo, "init", "--bare", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    (worktree / "tracked.txt").write_text("completed task\n", encoding="utf-8")
    pushed, receipt = manager.commit_and_push(str(worktree), "worker", "completed task")
    assert pushed, receipt
    published_sha = _git(remote, "rev-parse", "refs/heads/worker")
    assert published_sha == _git(worktree, "rev-parse", "HEAD")
    original_git = manager.git
    late_result = worktree / "late-result.txt"

    def concurrent_git(cwd, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            late_result.write_text("late collaborator result\n", encoding="utf-8")
        return original_git(cwd, *args, **kwargs)

    monkeypatch.setattr(manager, "git", concurrent_git)
    manager.remove_worktree(str(repo), str(worktree))

    assert late_result.read_text(encoding="utf-8") == "late collaborator result\n"
    assert _git(remote, "rev-parse", "refs/heads/worker") == published_sha
    assert _git(worktree, "rev-parse", "HEAD") == published_sha
    assert str(worktree) in caplog.text


def test_cleanup_keeps_locked_worktree(workspace, caplog):
    manager, repo, worktree = workspace
    _git(repo, "worktree", "lock", "--reason", "another worker is active", str(worktree))
    manager.remove_worktree(str(repo), str(worktree))
    assert worktree.is_dir()
    assert "locked another worker is active" in _git(repo, "worktree", "list", "--porcelain")
    assert str(worktree) in caplog.text


def test_cleanup_removes_clean_worktree_and_preserves_branch(workspace):
    manager, repo, worktree = workspace
    head = _git(worktree, "rev-parse", "HEAD")
    manager.remove_worktree(str(repo), str(worktree))
    assert not worktree.exists()
    assert _git(repo, "rev-parse", "refs/heads/worker") == head


def test_cleanup_keeps_persistent_worktree(workspace, monkeypatch):
    manager, repo, worktree = workspace
    monkeypatch.setattr(manager, "relay_persistent_worktree_path", lambda: str(worktree))

    def unexpected_git(*args, **kwargs):
        pytest.fail("persistent workspace must not invoke cleanup")

    monkeypatch.setattr(manager, "git", unexpected_git)
    manager.remove_worktree(str(repo), str(worktree))
    assert (worktree / "tracked.txt").read_text(encoding="utf-8") == "original\n"


@pytest.mark.parametrize(
    "error", [OSError("git unavailable"), subprocess.TimeoutExpired("git", 60)]
)
def test_cleanup_error_does_not_replace_task_receipt(workspace, monkeypatch, caplog, error):
    manager, repo, worktree = workspace

    def unavailable_git(*args, **kwargs):
        raise error

    monkeypatch.setattr(manager, "git", unavailable_git)
    manager.remove_worktree(str(repo), str(worktree))
    assert (worktree / "tracked.txt").read_text(encoding="utf-8") == "original\n"
    assert str(worktree) in caplog.text
