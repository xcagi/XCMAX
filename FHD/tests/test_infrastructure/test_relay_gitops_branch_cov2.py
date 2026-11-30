"""测试 app.infrastructure.relay.gitops 的分支覆盖。

覆盖目标：
- _git / _repo_root / _merge_base_branch / _branch_from_payload
- _verify_merged（自定义验证命令 / py 编译 / 无 py / 语法错误）
- git_diff（缺分支名 / 无差异 / 截断 / origin 未抓到退回本地）
- git_discard（缺分支名 / 推送失败 / 远端 ref 不存在容错）
- git_merge（缺分支名 / worktree 失败 / 合并冲突 / 验证失败 / 推送失败 / 异常）
- handle_git_op（diff / discard / merge / 未知 kind）
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _load_relay_gitops_module():
    path = Path(__file__).resolve().parents[2] / "app" / "infrastructure" / "relay" / "gitops.py"
    spec = importlib.util.spec_from_file_location("relay_gitops_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


relay_gitops = _load_relay_gitops_module()


def _completed(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["git"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class TestGitHelper:
    """_git / _repo_root / _merge_base_branch / _branch_from_payload 分支。"""

    def test_git_runs_subprocess_with_args(self) -> None:
        with patch.object(relay_gitops.subprocess, "run") as mock_run:
            mock_run.return_value = _completed(stdout="ok")
            result = relay_gitops._git("/tmp/repo", "status", timeout=10)
            assert result.stdout == "ok"
            mock_run.assert_called_once()

    def test_repo_root_finds_fhd_parent(self) -> None:
        with patch.object(
            Path, "resolve", return_value=Path("/x/FHD/app/infrastructure/relay/gitops.py")
        ):
            root = relay_gitops._repo_root()
            assert root == "/x"

    def test_repo_root_fallback_no_fhd(self) -> None:
        fake_path = MagicMock()
        fake_path.parents = [Path("/a"), Path("/a/b"), Path("/a/b/c"), Path("/a/b/c/d")]
        with patch.object(Path, "resolve", return_value=fake_path):
            root = relay_gitops._repo_root()
            assert root == "/a/b/c/d"

    def test_repo_root_from_payload_uses_verified_workspace_root(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir()
        with (
            patch.object(relay_gitops, "_repo_root", return_value="/fallback"),
            patch.object(
                relay_gitops,
                "resolve_verified_relay_workspace_root",
                return_value=str(tmp_path),
            ) as mock_resolve,
        ):
            root = relay_gitops._repo_root_from_payload(
                {"context": {"workspace_root": str(tmp_path)}}
            )
        assert root == str(tmp_path)
        mock_resolve.assert_called_once_with({"workspace_root": str(tmp_path)})

    def test_repo_root_from_payload_rejects_non_git_workspace(self, tmp_path: Path) -> None:
        with (
            patch.object(relay_gitops, "_repo_root", return_value="/fallback"),
            patch.object(
                relay_gitops,
                "resolve_verified_relay_workspace_root",
                return_value="",
            ),
        ):
            root = relay_gitops._repo_root_from_payload({"workspace_root": str(tmp_path)})
        assert root == "/fallback"

    def test_repo_root_from_payload_uses_inferred_workspace_root(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir()
        with (
            patch.object(relay_gitops, "_repo_root", return_value="/fallback"),
            patch.object(
                relay_gitops,
                "resolve_verified_relay_workspace_root",
                return_value=str(tmp_path),
            ),
        ):
            root = relay_gitops._repo_root_from_payload({})
        assert root == str(tmp_path)

    def test_merge_base_branch_uses_env_var(self) -> None:
        with patch.dict("os.environ", {"XCMAX_GIT_MERGE_BASE": "develop"}):
            assert relay_gitops._merge_base_branch("/repo") == "develop"

    def test_merge_base_branch_uses_symbolic_ref(self) -> None:
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(
                relay_gitops, "_git", return_value=_completed(stdout="main\n")
            ) as mock_git,
        ):
            assert relay_gitops._merge_base_branch("/repo") == "main"
            mock_git.assert_called_once()

    def test_merge_base_branch_fallback_when_empty(self) -> None:
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(relay_gitops, "_git", return_value=_completed(stdout="")),
        ):
            assert relay_gitops._merge_base_branch("/repo") == "main"

    def test_branch_from_payload_strips_origin_prefix(self) -> None:
        assert relay_gitops._branch_from_payload({"branch": "origin/feature/x"}) == "feature/x"

    def test_branch_from_payload_handles_none_payload(self) -> None:
        assert relay_gitops._branch_from_payload(None) == ""

    def test_branch_from_payload_handles_empty_branch(self) -> None:
        assert relay_gitops._branch_from_payload({"branch": ""}) == ""
        assert relay_gitops._branch_from_payload({"branch": "  "}) == ""


class TestVerifyMerged:
    """_verify_merged 分支覆盖。"""

    def test_custom_verify_command_success(self, tmp_path: Path) -> None:
        with patch.dict("os.environ", {"XCMAX_CLAUDE_VERIFY_CMD": "true"}):
            with patch.object(relay_gitops.subprocess, "run") as mock_run:
                mock_run.return_value = _completed(returncode=0)
                ok, msg = relay_gitops._verify_merged(str(tmp_path), "main")
                assert ok is True
                assert "通过" in msg
                assert mock_run.call_args.args[0] == ["true"]
                assert mock_run.call_args.kwargs["shell"] is False

    def test_custom_verify_command_failure(self, tmp_path: Path) -> None:
        with patch.dict("os.environ", {"XCMAX_CLAUDE_VERIFY_CMD": "false"}):
            with patch.object(relay_gitops.subprocess, "run") as mock_run:
                mock_run.return_value = _completed(stderr="boom", returncode=1)
                ok, msg = relay_gitops._verify_merged(str(tmp_path), "main")
                assert ok is False
                assert "boom" in msg

    def test_custom_verify_command_exception(self, tmp_path: Path) -> None:
        with patch.dict("os.environ", {"XCMAX_CLAUDE_VERIFY_CMD": "true"}):
            with patch.object(relay_gitops.subprocess, "run", side_effect=OSError("oops")):
                ok, msg = relay_gitops._verify_merged(str(tmp_path), "main")
                assert ok is False
                assert "异常" in msg

    def test_verify_no_py_changes(self, tmp_path: Path) -> None:
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(relay_gitops, "_git", return_value=_completed(stdout="readme.md\n")),
        ):
            ok, msg = relay_gitops._verify_merged(str(tmp_path), "main")
            assert ok is True
            assert "无 .py" in msg

    def test_verify_py_compile_success(self, tmp_path: Path) -> None:
        py_file = tmp_path / "ok.py"
        py_file.write_text("x = 1\n")
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(relay_gitops, "_git", return_value=_completed(stdout="ok.py\n")),
        ):
            ok, msg = relay_gitops._verify_merged(str(tmp_path), "main")
            assert ok is True
            assert "1 个 .py" in msg

    def test_verify_py_compile_error(self, tmp_path: Path) -> None:
        py_file = tmp_path / "bad.py"
        py_file.write_text("def (\n")
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(relay_gitops, "_git", return_value=_completed(stdout="bad.py\n")),
        ):
            ok, msg = relay_gitops._verify_merged(str(tmp_path), "main")
            assert ok is False
            assert "语法错误" in msg

    def test_verify_skips_missing_py_file(self, tmp_path: Path) -> None:
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(relay_gitops, "_git", return_value=_completed(stdout="missing.py\n")),
        ):
            ok, msg = relay_gitops._verify_merged(str(tmp_path), "main")
            assert ok is True
            # missing.py 在 py 列表中但文件不存在被跳过，仍计为 1 个 .py
            assert "1 个 .py" in msg


class TestGitDiff:
    """git_diff 分支覆盖。"""

    def test_diff_missing_branch_returns_failed(self) -> None:
        result = relay_gitops.git_diff({"branch": ""}, repo="/repo")
        assert result["ok"] is False
        assert result["_relay_status"] == "failed"
        assert "缺少分支名" in result["reply"]

    def test_diff_no_changes_returns_ok(self) -> None:
        with patch.object(relay_gitops, "_git") as mock_git:
            mock_git.side_effect = [
                _completed(stdout="main"),  # symbolic-ref
                _completed(returncode=0),  # fetch
                _completed(stdout="abc123\n"),  # merge-base origin
                _completed(stdout=""),  # diff
                _completed(stdout=""),  # diff --stat
            ]
            result = relay_gitops.git_diff({"branch": "feature"}, repo="/repo")
            assert result["ok"] is True
            assert "没有差异" in result["reply"]

    def test_diff_with_changes_returns_ok(self) -> None:
        with patch.object(relay_gitops, "_git") as mock_git:
            mock_git.side_effect = [
                _completed(stdout="main"),
                _completed(returncode=0),  # fetch
                _completed(stdout="abc123\n"),
                _completed(stdout="diff content"),
                _completed(stdout="stat line"),
            ]
            result = relay_gitops.git_diff({"branch": "feature"}, repo="/repo")
            assert result["ok"] is True
            assert "diff" in result["reply"]

    def test_diff_truncates_long_output(self) -> None:
        long_text = "x" * 7000
        with patch.object(relay_gitops, "_git") as mock_git:
            mock_git.side_effect = [
                _completed(stdout="main"),
                _completed(returncode=0),  # fetch
                _completed(stdout="abc123\n"),
                _completed(stdout=long_text),
                _completed(stdout="stat"),
            ]
            result = relay_gitops.git_diff({"branch": "feature"}, repo="/repo")
            assert result["ok"] is True
            assert "已截断" in result["reply"]

    def test_diff_fallback_to_local_branch_when_origin_missing(self) -> None:
        with patch.object(relay_gitops, "_git") as mock_git:
            mock_git.side_effect = [
                _completed(stdout="main"),
                _completed(returncode=0),  # fetch
                _completed(stdout=""),  # merge-base origin empty
                _completed(stdout="localbase\n"),  # merge-base local
                _completed(stdout="diff"),
                _completed(stdout="stat"),
            ]
            result = relay_gitops.git_diff({"branch": "feature"}, repo="/repo")
            assert result["ok"] is True


class TestGitDiscard:
    """git_discard 分支覆盖。"""

    def test_discard_missing_branch_returns_failed(self) -> None:
        result = relay_gitops.git_discard({"branch": ""}, repo="/repo")
        assert result["ok"] is False
        assert "缺少分支名" in result["reply"]

    def test_discard_success(self) -> None:
        with patch.object(relay_gitops, "_git") as mock_git:
            mock_git.side_effect = [
                _completed(stdout=f"{'a' * 40}\trefs/heads/feature\n"),
                _completed(returncode=0),  # push delete
                _completed(returncode=0),  # branch -D
            ]
            result = relay_gitops.git_discard({"branch": "feature"}, repo="/repo")
            assert result["ok"] is True
            assert "已丢弃" in result["reply"]

    def test_discard_remote_ref_not_exist_is_ok(self) -> None:
        with patch.object(relay_gitops, "_git") as mock_git:
            mock_git.side_effect = [
                _completed(returncode=2),  # precise remote ref readback: absent
                _completed(returncode=0),
            ]
            result = relay_gitops.git_discard({"branch": "feature"}, repo="/repo")
            assert result["ok"] is True
            assert all(call.args[1] != "push" for call in mock_git.call_args_list)

    def test_discard_push_failure_returns_failed(self) -> None:
        with patch.object(relay_gitops, "_git") as mock_git:
            mock_git.side_effect = [
                _completed(stdout=f"{'a' * 40}\trefs/heads/feature\n"),
                _completed(returncode=1, stderr="push failed"),
            ]
            result = relay_gitops.git_discard({"branch": "feature"}, repo="/repo")
            assert result["ok"] is False
            assert "丢弃失败" in result["reply"]
            assert all(call.args[1] != "branch" for call in mock_git.call_args_list)

    @pytest.mark.parametrize("stage", ["remote", "local"])
    def test_discard_unreadable_ref_does_not_report_absent(self, stage) -> None:
        with patch.object(relay_gitops, "_git") as mock_git:
            mock_git.side_effect = (
                [
                    _completed(stdout=f"{'a' * 40}\trefs/heads/feature\n"),
                    _completed(),
                    _completed(returncode=1, stderr="local delete failed"),
                ]
                if stage == "local"
                else []
            ) + [
                _completed(returncode=128, stderr="permission denied"),
            ]
            result = relay_gitops.git_discard({"branch": "feature"}, repo="/repo")
            assert result["ok"] is False
            assert result["_relay_status"] == "failed"
            if stage == "remote":
                assert all(call.args[1] != "branch" for call in mock_git.call_args_list)


@pytest.fixture
def discard_repositories(tmp_path):
    """A real local branch and bare origin; never contacts GitHub."""
    repo, remote = tmp_path / "local", tmp_path / "origin.git"
    repo.mkdir()

    def git(*args, cwd=repo, check=True):
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check
        )

    git("init", "--bare", "--initial-branch=main", str(remote))
    git("init", "--initial-branch=main")
    git("config", "user.name", "Relay discard fixture")
    git("config", "user.email", "relay-fixture@example.invalid")
    (repo / "source.txt").write_text("base\n", encoding="utf-8")
    git("add", "source.txt")
    git("commit", "-m", "base")
    git("remote", "add", "origin", str(remote))
    git("push", "origin", "main")
    git("checkout", "-b", "feature")
    (repo / "source.txt").write_text("feature\n", encoding="utf-8")
    git("commit", "-am", "feature")
    git("push", "origin", "feature")
    git("checkout", "main")
    return repo, remote, git


def test_discard_rejected_remote_keeps_unpublished_commit(discard_repositories):
    repo, remote, git = discard_repositories
    git("checkout", "feature")
    (repo / "unpublished.txt").write_text("sole local change\n", encoding="utf-8")
    git("add", "unpublished.txt")
    git("commit", "-m", "unpublished change")
    head = git("rev-parse", "HEAD").stdout.strip()
    git("checkout", "main")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'remote ref does not exist' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o700)

    result = relay_gitops.git_discard({"branch": "feature"}, repo=str(repo))

    assert result["ok"] is False
    assert result["_relay_status"] == "failed"
    assert git("rev-parse", "refs/heads/feature").stdout.strip() == head
    assert git("show", "feature:unpublished.txt").stdout == "sole local change\n"
    assert git("rev-parse", "refs/heads/feature", cwd=remote).stdout.strip() != head


@pytest.mark.parametrize("linked", [False, True])
def test_discard_in_use_local_branch_reports_partial_failure(
    discard_repositories, tmp_path, linked
):
    repo, remote, git = discard_repositories
    if linked:
        git("worktree", "add", str(tmp_path / "active-worktree"), "feature")
    else:
        git("checkout", "feature")
    head = git("rev-parse", "refs/heads/feature").stdout.strip()

    result = relay_gitops.git_discard({"branch": "feature"}, repo=str(repo))

    assert result["ok"] is False
    assert result["_relay_status"] == "failed"
    assert "本地丢弃失败" in result["reply"]
    assert (
        git(
            "show-ref", "--verify", "--quiet", "refs/heads/feature", cwd=remote, check=False
        ).returncode
        == 1
    )
    assert git("rev-parse", "refs/heads/feature").stdout.strip() == head


def test_discard_removes_requested_refs_and_repeats_safely(discard_repositories):
    repo, remote, git = discard_repositories
    main = git("rev-parse", "refs/heads/main").stdout
    for _ in range(2):
        result = relay_gitops.git_discard({"branch": "feature"}, repo=str(repo))
        assert result["ok"] is True
        for cwd in (repo, remote):
            assert (
                git(
                    "show-ref", "--verify", "--quiet", "refs/heads/feature", cwd=cwd, check=False
                ).returncode
                == 1
            )
            assert git("rev-parse", "refs/heads/main", cwd=cwd).stdout == main


def test_discard_keeps_same_named_tag_and_accepts_origin_prefix(discard_repositories):
    repo, remote, git = discard_repositories
    git("tag", "feature")
    git("push", "origin", "refs/tags/feature:refs/tags/feature")
    tag = git("rev-parse", "refs/tags/feature", cwd=remote).stdout

    result = relay_gitops.git_discard({"branch": "origin/feature"}, repo=str(repo))

    assert result["ok"] is True
    assert git("rev-parse", "refs/tags/feature", cwd=remote).stdout == tag
    for cwd in (repo, remote):
        assert (
            git(
                "show-ref", "--verify", "--quiet", "refs/heads/feature", cwd=cwd, check=False
            ).returncode
            == 1
        )


@pytest.mark.parametrize("branch", ["refs/tags/feature", "refs/heads/feature"])
def test_discard_namespace_shaped_name_only_addresses_that_branch(discard_repositories, branch):
    repo, remote, git = discard_repositories
    git("tag", "feature")
    git("push", "origin", "refs/tags/feature:refs/tags/feature")
    git("branch", branch)  # This explicitly requested local branch has never been pushed.
    protected = {
        ref: git("rev-parse", ref, cwd=remote).stdout
        for ref in ("refs/tags/feature", "refs/heads/feature")
    }

    result = relay_gitops.git_discard({"branch": branch}, repo=str(repo))

    assert result["ok"] is True
    for ref, sha in protected.items():
        assert git("rev-parse", ref, cwd=remote).stdout == sha
    assert (
        git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 1
    )


def test_discard_ref_suffix_match_preserves_both_branches(discard_repositories):
    repo, remote, git = discard_repositories
    head = git("rev-parse", "refs/heads/feature").stdout
    nested = "refs/heads/refs/heads/feature"
    git("update-ref", nested, head.strip(), cwd=remote)
    git("update-ref", "-d", "refs/heads/feature", cwd=remote)

    result = relay_gitops.git_discard({"branch": "feature"}, repo=str(repo))

    assert result["ok"] is False
    assert result["_relay_status"] == "failed"
    assert git("rev-parse", nested, cwd=remote).stdout == head
    assert git("rev-parse", "refs/heads/feature").stdout == head


@pytest.mark.parametrize(
    "scenario", ["fresh", "fetch_failed", "invalid_python", "diff_failed", "diff_failed_partial"]
)
def test_merge_reads_fresh_inputs_before_writing(
    discard_repositories, tmp_path, monkeypatch, scenario
):
    repo, remote, git = discard_repositories
    worker = tmp_path / "worker"
    git("clone", str(remote), str(worker))
    git("config", "user.name", "Relay merge fixture", cwd=worker)
    git("config", "user.email", "relay-fixture@example.invalid", cwd=worker)
    cached = git("rev-parse", "refs/remotes/origin/feature", cwd=worker).stdout
    original_main = git("rev-parse", "refs/heads/main", cwd=remote).stdout
    git("checkout", "feature")
    content = (
        "def broken(:\n"
        if scenario in {"invalid_python", "diff_failed", "diff_failed_partial"}
        else "LATEST = 2\n"
    )
    (repo / "latest.py").write_text(content, encoding="utf-8")
    git("add", "latest.py")
    git("commit", "-m", "latest remote source")
    git("push", "origin", "feature")
    latest = git("rev-parse", "refs/heads/feature", cwd=remote).stdout.strip()
    assert cached.strip() != latest
    calls = []
    original_git = relay_gitops._git

    def observed_git(cwd, *args, **kwargs):
        calls.append(args)
        if (scenario == "fetch_failed" and args[:2] == ("fetch", "origin")) or (
            scenario.startswith("diff_failed") and args[:2] == ("diff", "--name-only")
        ):
            return _completed(
                returncode=128,
                stdout="source.txt\n" if scenario == "diff_failed_partial" else "",
                stderr="injected Git read failure",
            )
        return original_git(cwd, *args, **kwargs)

    monkeypatch.delenv("XCMAX_CLAUDE_VERIFY_CMD", raising=False)
    monkeypatch.delenv("XCMAX_GIT_MERGE_BASE", raising=False)
    monkeypatch.setattr(relay_gitops, "_git", observed_git)

    result = relay_gitops.git_merge({"branch": "feature"}, repo=str(worker))

    if scenario == "fresh":
        assert result["ok"] is True
        assert git("show", "refs/heads/main:latest.py", cwd=remote).stdout == content
        git("merge-base", "--is-ancestor", latest, "refs/heads/main", cwd=remote)
    else:
        assert result["ok"] is False
        assert result["_relay_status"] == "failed"
        assert git("rev-parse", "refs/heads/main", cwd=remote).stdout == original_main
        assert not any(args[0] == "push" for args in calls)
        if scenario == "fetch_failed":
            assert not any(args[0] in {"worktree", "merge"} for args in calls)
    assert git("worktree", "list", "--porcelain", cwd=worker).stdout.count("worktree ") == 1


class TestGitMerge:
    """git_merge 分支覆盖。"""

    def test_merge_missing_branch_returns_failed(self) -> None:
        result = relay_gitops.git_merge({"branch": ""}, repo="/repo")
        assert result["ok"] is False
        assert "缺少分支名" in result["reply"]

    def test_merge_worktree_add_failure(self) -> None:
        with (
            patch.object(relay_gitops, "_git") as mock_git,
            patch.object(relay_gitops, "_verify_merged"),
            patch.object(relay_gitops, "_merge_base_branch", return_value="main"),
        ):
            mock_git.side_effect = [
                _completed(returncode=0),  # fetch
                _completed(returncode=1, stderr="worktree add failed"),  # worktree add
                _completed(returncode=0),  # worktree remove (finally)
            ]
            result = relay_gitops.git_merge({"branch": "feature"}, repo="/repo")
            assert result["ok"] is False
            assert "准备合并环境失败" in result["reply"]

    def test_merge_conflict_aborts(self) -> None:
        with (
            patch.object(relay_gitops, "_git") as mock_git,
            patch.object(relay_gitops, "_verify_merged"),
            patch.object(relay_gitops, "_merge_base_branch", return_value="main"),
        ):
            mock_git.side_effect = [
                _completed(returncode=0),  # fetch
                _completed(returncode=0),  # worktree add
                _completed(returncode=1, stdout="conflict"),  # merge
                _completed(returncode=0),  # merge --abort
                _completed(returncode=0),  # worktree remove (finally)
            ]
            result = relay_gitops.git_merge({"branch": "feature"}, repo="/repo")
            assert result["ok"] is False
            assert "冲突" in result["reply"]

    def test_merge_verify_failure(self) -> None:
        with (
            patch.object(relay_gitops, "_git") as mock_git,
            patch.object(relay_gitops, "_verify_merged", return_value=(False, "verify failed")),
            patch.object(relay_gitops, "_merge_base_branch", return_value="main"),
        ):
            mock_git.side_effect = [
                _completed(returncode=0),  # fetch
                _completed(returncode=0),  # worktree add
                _completed(returncode=0),  # merge
                _completed(returncode=0),  # worktree remove (finally)
            ]
            result = relay_gitops.git_merge({"branch": "feature"}, repo="/repo")
            assert result["ok"] is False
            assert "验证未通过" in result["reply"]

    def test_merge_push_failure(self) -> None:
        with (
            patch.object(relay_gitops, "_git") as mock_git,
            patch.object(relay_gitops, "_verify_merged", return_value=(True, "ok")),
            patch.object(relay_gitops, "_merge_base_branch", return_value="main"),
        ):
            mock_git.side_effect = [
                _completed(returncode=0),  # fetch
                _completed(returncode=0),  # worktree add
                _completed(returncode=0),  # merge
                _completed(returncode=1, stderr="push failed"),  # push
                _completed(returncode=0),  # worktree remove (finally)
            ]
            result = relay_gitops.git_merge({"branch": "feature"}, repo="/repo")
            assert result["ok"] is False
            assert "推送" in result["reply"] and "失败" in result["reply"]

    def test_merge_success(self) -> None:
        with (
            patch.object(relay_gitops, "_git") as mock_git,
            patch.object(relay_gitops, "_verify_merged", return_value=(True, "ok")),
            patch.object(relay_gitops, "_merge_base_branch", return_value="main"),
        ):
            mock_git.side_effect = [
                _completed(returncode=0),  # fetch
                _completed(returncode=0),  # worktree add
                _completed(returncode=0),  # merge
                _completed(returncode=0),  # push
                _completed(returncode=0),  # worktree remove (finally)
            ]
            result = relay_gitops.git_merge({"branch": "feature"}, repo="/repo")
            assert result["ok"] is True
            assert "已合并" in result["reply"]

    def test_merge_exception_returns_failed(self) -> None:
        # fetch 在 try 块外，必须成功；worktree add 在 try 块内，抛异常触发 except
        with (
            patch.object(relay_gitops, "_git") as mock_git,
            patch.object(relay_gitops, "_merge_base_branch", return_value="main"),
        ):
            mock_git.side_effect = [
                _completed(returncode=0),  # fetch (outside try, must succeed)
                OSError("boom"),  # worktree add (inside try, triggers except)
                _completed(returncode=0),  # worktree remove (finally)
            ]
            result = relay_gitops.git_merge({"branch": "feature"}, repo="/repo")
            assert result["ok"] is False
            assert "合并异常" in result["reply"]


class TestHandleGitOp:
    """handle_git_op 分支覆盖。"""

    def test_handle_diff(self) -> None:
        with patch.object(relay_gitops, "git_diff", return_value={"ok": True}) as mock_diff:
            result = relay_gitops.handle_git_op("git.diff", {"branch": "x"})
            assert result == {"ok": True}
            mock_diff.assert_called_once()

    def test_handle_discard(self) -> None:
        with patch.object(relay_gitops, "git_discard", return_value={"ok": True}) as mock_d:
            result = relay_gitops.handle_git_op("git.discard", {"branch": "x"})
            assert result == {"ok": True}
            mock_d.assert_called_once()

    def test_handle_merge(self) -> None:
        with patch.object(relay_gitops, "git_merge", return_value={"ok": True}) as mock_m:
            result = relay_gitops.handle_git_op("git.merge", {"branch": "x"})
            assert result == {"ok": True}
            mock_m.assert_called_once()

    def test_handle_unknown_kind(self) -> None:
        result = relay_gitops.handle_git_op("git.unknown", {})
        assert result["ok"] is False
        assert "未知 git 操作" in result["reply"]
