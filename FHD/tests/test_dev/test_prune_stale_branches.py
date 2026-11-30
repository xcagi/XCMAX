"""test_prune_stale_branches.py — scripts/dev/prune_stale_branches.py 单元测试。

覆盖：
- 分类纯函数（classify）：active / stale / deletable / protected 边界
- 保护规则（is_protected_branch / resolve_protection）：main/develop/release/*/当前分支/开放 PR
- --before / --behind / --stale-days 阈值
- 开放 PR 分支永不 deletable（即使 --also-open-pr 纳入候选也只提示不删除）
- apply_deletions：缺少共享生命周期回执时，即使候选已入 main 也不删除
- parse_args 默认值
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.dev import prune_stale_branches as psb

TODAY = dt.date(2026, 8, 5)
OLD = "2025-01-01"  # 远早于 stale_days
RECENT = "2026-07-20"  # 距 TODAY(2026-08-05) 16 天，在 stale_days=30 内 → active
HEAD_SHA = "a" * 40
MAIN_SHA = "b" * 40
REPOSITORY = "xcagi/XCMAX"


def _mk(
    name: str,
    date: str = OLD,
    ahead: int = 0,
    behind: int = 10,
    merged: bool = True,
    open_pr: bool = False,
    protected: bool = False,
) -> psb.BranchInfo:
    return psb.BranchInfo(
        name=name,
        last_commit_iso=date,
        ahead=ahead,
        behind=behind,
        merged=merged,
        open_pr=open_pr,
        protected=protected,
        head_sha=HEAD_SHA,
        main_sha=MAIN_SHA,
        repository=REPOSITORY,
    )


def _classify(info: psb.BranchInfo, **kw) -> psb.BranchInfo:
    return psb.classify(
        info,
        today=TODAY,
        stale_days=kw.pop("stale_days", 30),
        behind_threshold=kw.pop("behind_threshold", 0),
        only_before=kw.pop("only_before", None),
    )


# --------------------------------------------------------------------------- #
# 保护规则
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["main", "develop", "release/1.0", "release/v2.0.1"])
def test_is_protected_reserved(name: str):
    assert psb.is_protected_branch(name, current_branch="feat/desktop-native-capabilities")


def test_is_protected_current_branch():
    assert psb.is_protected_branch(
        "feat/desktop-native-capabilities", "feat/desktop-native-capabilities"
    )


def test_is_protected_not_for_feature():
    assert not psb.is_protected_branch("feat/foo", "feat/desktop-native-capabilities")


def test_resolve_protection_open_pr_default_protected():
    # 默认：开放 PR 分支受保护（跳过）
    assert psb.resolve_protection("feat/foo", "cur", open_pr=True, include_open_pr=False)


def test_resolve_protection_open_pr_included_when_flag():
    # --also-open-pr：开放 PR 分支不再因 open PR 受保护，进入候选
    assert not psb.resolve_protection("feat/foo", "cur", open_pr=True, include_open_pr=True)


def test_resolve_protection_non_pr_feature():
    assert not psb.resolve_protection("feat/foo", "cur", open_pr=False, include_open_pr=False)


# --------------------------------------------------------------------------- #
# 分类
# --------------------------------------------------------------------------- #


def test_classify_protected_never_deletable():
    info = _mk("main", protected=True, merged=True)
    _classify(info)
    assert info.category == psb.PROTECTED
    assert info.deletable is False


def test_classify_recent_is_active():
    info = _mk("feat/recent", date=RECENT)
    _classify(info)
    assert info.category == psb.ACTIVE
    assert info.deletable is False


def test_classify_stale_not_merged():
    info = _mk("feat/stale-unmerged", merged=False)
    _classify(info)
    assert info.category == psb.STALE
    assert info.deletable is False


def test_classify_stale_merged_but_behind_below_threshold():
    # behind(10) < 阈值(50) → 仅 stale，不可删
    info = _mk("feat/behind-low", behind=10, merged=True)
    _classify(info, behind_threshold=50)
    assert info.category == psb.STALE
    assert info.deletable is False


def test_classify_deletable():
    info = _mk("feat/merged-stale", behind=121, merged=True)
    _classify(info)
    assert info.category == psb.DELETABLE
    assert info.deletable is True


def test_classify_stale_days_threshold():
    # 13 天前提交，stale_days=30 → 不陈旧 → active
    recent = (TODAY - dt.timedelta(days=13)).isoformat()
    info = _mk("feat/13-days", date=recent)
    _classify(info, stale_days=30)
    assert info.category == psb.ACTIVE
    # 但 stale_days=7 → 陈旧且已合并 → deletable
    info2 = _mk("feat/13-days-7", date=recent)
    _classify(info2, stale_days=7)
    assert info2.category == psb.DELETABLE


def test_classify_before_filter_recent_branch_excluded():
    # only_before=2025-06-01，但分支 2026-07-01 有提交 → active（不纳入清理）
    info = _mk("feat/after-before", date="2026-07-01", merged=True)
    _classify(info, only_before=dt.date(2025, 6, 1))
    assert info.category == psb.ACTIVE
    assert info.deletable is False


def test_classify_before_filter_old_branch_eligible():
    info = _mk("feat/before-cutoff", date="2025-01-01", merged=True)
    _classify(info, only_before=dt.date(2025, 6, 1))
    assert info.category == psb.DELETABLE


def test_classify_open_pr_keeps_category_but_never_deletable():
    # 开放 PR + 已合并 + 陈旧 + behind 足够 → 落入 deletable 分类，但 deletable=False
    info = _mk("feat/open-pr", open_pr=True, behind=200, merged=True)
    _classify(info)
    assert info.category == psb.DELETABLE
    assert info.deletable is False


# --------------------------------------------------------------------------- #
# 删除执行
# --------------------------------------------------------------------------- #


def test_apply_requires_lifecycle_receipt_even_for_deletable_candidate(tmp_path: Path):
    deletable = _mk("feat/to-delete", behind=100, merged=True)
    _classify(deletable)
    open_pr_candidate = _mk("feat/open-pr-candidate", behind=100, merged=True, open_pr=True)
    _classify(open_pr_candidate)
    stale = _mk("feat/stale-keep", merged=False)
    _classify(stale)
    protected = _mk("release/1.0", protected=True)
    _classify(protected)

    deleted_remote: list[str] = []
    deleted_local: list[str] = []

    class _R:
        returncode = 0
        stderr = ""

    with (
        patch.object(psb, "revalidate_candidate") as revalidate,
        patch.object(
            psb,
            "delete_remote",
            side_effect=lambda n, cwd=None, **kw: (_R(), deleted_remote.append(n))[0],
        ),
        patch.object(
            psb,
            "delete_local",
            side_effect=lambda n, cwd=None, **kw: (_R(), deleted_local.append(n))[0],
        ),
        patch.object(psb, "local_branch_exists", return_value=True),
    ):
        deleted, failed = psb.apply_deletions(
            [deletable, open_pr_candidate, stale, protected],
            prune_local=True,
            cwd=tmp_path,
        )

    assert deleted == 0
    assert failed == 1
    assert deleted_remote == []
    assert deleted_local == []
    revalidate.assert_not_called()
    # 开放 PR / stale / protected 不会被删除
    assert "feat/open-pr-candidate" not in deleted_remote
    assert "feat/stale-keep" not in deleted_remote
    assert "release/1.0" not in deleted_remote


def test_apply_deletions_does_not_touch_local_without_prune_local(tmp_path: Path):
    deletable = _mk("feat/to-delete-remote-only", behind=50, merged=True)
    _classify(deletable)

    class _R:
        returncode = 0
        stderr = ""

    with (
        patch.object(psb, "delete_remote", return_value=_R()) as dr,
        patch.object(psb, "delete_local") as dl,
        patch.object(psb, "local_branch_exists", return_value=True),
    ):
        assert psb.apply_deletions([deletable], prune_local=False, cwd=tmp_path) == (0, 1)

    dl.assert_not_called()
    dr.assert_not_called()


def test_dry_run_defaults_do_not_delete():
    ns = psb.parse_args([])
    assert ns.apply is False
    assert ns.list_all is False
    assert ns.prune_local is False
    assert ns.also_open_pr is False
    assert ns.before is None
    assert ns.behind == psb.DEFAULT_BEHIND
    assert ns.stale_days == psb.DEFAULT_STALE_DAYS


def test_parse_args_apply_flag():
    ns = psb.parse_args(
        [
            "--apply",
            "--prune-local",
            "--before",
            "2025-01-01",
            "--behind",
            "50",
            "--stale-days",
            "60",
        ]
    )
    assert ns.apply is True
    assert ns.prune_local is True
    assert ns.before == dt.date(2025, 1, 1)
    assert ns.behind == 50
    assert ns.stale_days == 60


def test_parse_args_invalid_date():
    with pytest.raises(SystemExit):
        psb.parse_args(["--before", "not-a-date"])


def test_main_dry_run_does_not_call_apply_deletions(tmp_path: Path):
    # dry-run（无 --apply）：apply_deletions 绝不被调用
    with (
        patch.object(psb, "build_report", return_value=[]),
        patch.object(psb, "print_report"),
        patch.object(psb, "apply_deletions") as app,
    ):
        rc = psb.main(["--repo", str(tmp_path)])
    assert rc == 0
    app.assert_not_called()


def test_main_apply_calls_apply_deletions(tmp_path: Path):
    with (
        patch.object(psb, "build_report", return_value=[]),
        patch.object(psb, "print_report"),
        patch.object(psb, "apply_deletions", return_value=(0, 0)) as app,
    ):
        rc = psb.main(["--apply", "--repo", str(tmp_path)])
    assert rc == 0
    app.assert_called_once()


def _pr(number: int, *, head_repo: str = REPOSITORY, base: str = "main") -> dict:
    return {
        "number": number,
        "state": "OPEN",
        "isDraft": number % 2 == 0,
        "headRefName": f"codex/task-{number}",
        "headRefOid": HEAD_SHA,
        "headRepository": {"nameWithOwner": head_repo},
        "baseRefName": base,
        "baseRefOid": MAIN_SHA,
        "baseRepository": {"nameWithOwner": REPOSITORY},
    }


def _page(nodes: list[dict], total: int, *, more: bool = False, cursor=None) -> dict:
    return {
        "data": {
            "repository": {
                "nameWithOwner": REPOSITORY,
                "pullRequests": {
                    "totalCount": total,
                    "nodes": nodes,
                    "pageInfo": {"hasNextPage": more, "endCursor": cursor},
                },
            }
        }
    }


def _graphql_output(payload: dict | str, *, code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        ["gh", "api", "graphql"],
        code,
        payload if isinstance(payload, str) else json.dumps(payload),
        "permission denied" if code else "",
    )


@pytest.mark.parametrize("count", [31, 130, 207])
def test_open_pr_inventory_reads_every_page_and_keeps_drafts(count: int, tmp_path: Path):
    nodes = [_pr(number) for number in range(1, count + 1)]
    pages = [
        _page(
            nodes[start : start + 100],
            count,
            more=start + 100 < count,
            cursor=f"cursor-{start + 100}",
        )
        for start in range(0, count, 100)
    ]
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(
            psb.subprocess, "run", side_effect=[_graphql_output(page) for page in pages]
        ) as run,
    ):
        branches = psb.list_open_pr_branches(tmp_path)
    assert branches == {"main", *(node["headRefName"] for node in nodes)}
    assert run.call_count == len(pages)
    for page_number, call in enumerate(run.call_args_list[1:], start=1):
        assert f"after=cursor-{page_number * 100}" in call.args[0]


def test_open_pr_base_is_protected_even_when_head_belongs_to_a_fork(tmp_path: Path):
    payload = _page([_pr(1, head_repo="outside/fork", base="codex/integration")], 1)
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb.subprocess, "run", return_value=_graphql_output(payload)),
    ):
        branches = psb.list_open_pr_branches(tmp_path)
    assert branches == {"codex/integration"}
    assert psb.resolve_protection(
        "codex/integration", "main", "codex/integration" in branches, False
    )


def test_confirmed_empty_pr_inventory_is_distinct_from_failed_read(tmp_path: Path):
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb.subprocess, "run", return_value=_graphql_output(_page([], 0))),
    ):
        assert psb.list_open_pr_branches(tmp_path) == set()


@pytest.mark.parametrize(
    "payload",
    [
        "not JSON",
        '{"data":',
        {},
        {"data": {"repository": None}},
        {"errors": [{"message": "rate limited"}], **_page([], 0)},
        _page([_pr(1), _pr(1)], 2),
        _page([_pr(1)], 2),
        _page([], 1, more=True, cursor="next"),
        _page([_pr(1)], 2, more=True),
        _page([_pr(1)], True),
        _page([_pr(1)], -1),
    ],
    ids=[
        "garbled",
        "truncated-json",
        "missing-data",
        "inaccessible-repository",
        "graphql-error-with-data",
        "duplicate-pr",
        "incomplete-count",
        "empty-continuation",
        "missing-cursor",
        "boolean-count",
        "negative-count",
    ],
)
def test_invalid_pr_inventory_fails_closed(payload, tmp_path: Path):
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb.subprocess, "run", return_value=_graphql_output(payload)),
        pytest.raises(psb.PruneBlocked),
    ):
        psb.list_open_pr_branches(tmp_path)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("headRefOid", "not-a-sha"),
        ("baseRefOid", None),
        ("headRepository", None),
        ("baseRepository", {"nameWithOwner": "other/repository"}),
        ("state", "CLOSED"),
    ],
)
def test_pr_identity_gaps_do_not_become_unprotected_branches(field, value, tmp_path: Path):
    node = _pr(1)
    node[field] = value
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb.subprocess, "run", return_value=_graphql_output(_page([node], 1))),
        pytest.raises(psb.PruneBlocked),
    ):
        psb.list_open_pr_branches(tmp_path)


@pytest.mark.parametrize(
    "second",
    [
        _page([_pr(2)], 3),
        _page([_pr(1)], 2),
        _page([_pr(2)], 2, more=True, cursor="cursor-1"),
    ],
    ids=["count-changed", "repeated-row", "repeated-cursor"],
)
def test_pagination_drift_fails_closed(second, tmp_path: Path):
    first = _page([_pr(1)], 2, more=True, cursor="cursor-1")
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(
            psb.subprocess,
            "run",
            side_effect=[_graphql_output(first), _graphql_output(second)],
        ),
        pytest.raises(psb.PruneBlocked),
    ):
        psb.list_open_pr_branches(tmp_path)


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError("gh missing"),
        subprocess.TimeoutExpired("gh", 30),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ],
    ids=["missing-cli", "timeout", "invalid-utf8"],
)
def test_pr_read_failures_do_not_return_empty_inventory(failure, tmp_path: Path):
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb.subprocess, "run", side_effect=failure),
        pytest.raises(psb.PruneBlocked),
    ):
        psb.list_open_pr_branches(tmp_path)


def test_pr_api_nonzero_exit_is_blocked(tmp_path: Path):
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb.subprocess, "run", return_value=_graphql_output(_page([], 0), code=1)),
        pytest.raises(psb.PruneBlocked),
    ):
        psb.list_open_pr_branches(tmp_path)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_DATE": "2025-01-01T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2025-01-01T00:00:00+00:00",
        },
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def git_branches(tmp_path: Path):
    """A real local bare origin; these tests never write to GitHub."""
    origin, checkout = tmp_path / "origin.git", tmp_path / "checkout"
    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(origin))
    _git(tmp_path, "init", "--initial-branch=main", str(checkout))
    _git(checkout, "config", "user.name", "Prune contract test")
    _git(checkout, "config", "user.email", "prune@example.invalid")
    _git(checkout, "commit", "--allow-empty", "-m", "original branch work")
    head = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "branch", "codex/finished")
    _git(checkout, "commit", "--allow-empty", "-m", "main includes branch work")
    main = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "remote", "add", "origin", str(origin))
    _git(checkout, "push", "origin", "main", "codex/finished")
    return checkout, origin, head, main


def _git_candidate(head: str, main: str) -> psb.BranchInfo:
    info = _mk("codex/finished", behind=1)
    info.head_sha, info.main_sha = head, main
    return _classify(info)


def test_public_remote_deletion_preserves_new_commit_without_lifecycle_receipt(git_branches):
    checkout, origin, old, main = git_branches
    # Another writer advances the remote after the observed deletion candidate.
    _git(origin, "update-ref", "refs/heads/codex/finished", main, old)
    with pytest.raises(psb.PruneBlocked):
        psb.delete_remote("codex/finished", cwd=checkout, expected_sha=old)
    assert _git(origin, "rev-parse", "refs/heads/codex/finished") == main
    assert _git(checkout, "rev-parse", "refs/heads/codex/finished") == old


def test_public_remote_deletion_requires_lifecycle_receipt_even_for_same_head(git_branches):
    checkout, origin, old, main = git_branches
    with pytest.raises(psb.PruneBlocked):
        psb.delete_remote("codex/finished", cwd=checkout, expected_sha=old)
    assert psb.remote_heads(checkout)["codex/finished"] == old
    assert _git(origin, "rev-parse", "refs/heads/main") == main


def test_manual_apply_does_not_bypass_missing_lifecycle_receipt(tmp_path: Path, capsys):
    info = _classify(_mk("codex/finished"))
    with (
        patch.object(psb, "revalidate_candidate") as revalidate,
        patch.object(psb, "delete_remote") as remote,
        patch.object(psb, "delete_local") as local,
    ):
        deleted, failed = psb.apply_deletions([info], prune_local=True, cwd=tmp_path)
    assert (deleted, failed) == (0, 1)
    revalidate.assert_not_called()
    remote.assert_not_called()
    local.assert_not_called()
    output = capsys.readouterr().out
    assert "BLOCKED" in output
    assert "lifecycle" in output and "receipt" in output
    assert "[deleted]" not in output


@pytest.mark.parametrize(
    "keep_reason", ["same-local-head", "different-local-head", "active-worktree"]
)
def test_local_independent_work_is_preserved_by_helper(git_branches, keep_reason):
    checkout, _, old, main = git_branches
    if keep_reason == "different-local-head":
        _git(checkout, "branch", "-f", "codex/finished", main)
        expected_local = main
    elif keep_reason == "active-worktree":
        worktree = checkout.parent / "active-worktree"
        _git(checkout, "worktree", "add", str(worktree), "codex/finished")
        (worktree / "unfinished.txt").write_text("uncommitted active work", encoding="utf-8")
        expected_local = old
    else:
        expected_local = old
    with pytest.raises(psb.PruneBlocked):
        psb.delete_local("codex/finished", checkout, expected_sha=old, main_sha=main)
    assert psb.remote_heads(checkout)["codex/finished"] == old
    assert _git(checkout, "rev-parse", "refs/heads/codex/finished") == expected_local
    if keep_reason == "active-worktree":
        assert (worktree / "unfinished.txt").read_text(
            encoding="utf-8"
        ) == "uncommitted active work"
        assert _git(worktree, "branch", "--show-current") == "codex/finished"


def test_real_merged_branch_is_retained_without_shared_lifecycle_receipt(git_branches):
    checkout, _, old, main = git_branches
    deleted, failed = psb.apply_deletions(
        [_git_candidate(old, main)], prune_local=True, cwd=checkout
    )
    assert (deleted, failed) == (0, 1)
    assert _git(checkout, "rev-parse", "refs/heads/codex/finished") == old
    assert psb.remote_heads(checkout)["codex/finished"] == old
    assert _git(checkout, "rev-parse", "HEAD") == main


def test_main_reports_read_failure_as_blocked_not_empty_success(tmp_path: Path, capsys):
    with (
        patch.object(psb, "build_report", side_effect=psb.PruneBlocked("PR inventory unavailable")),
        patch.object(psb, "apply_deletions") as apply,
    ):
        assert psb.main(["--apply", "--repo", str(tmp_path)]) != 0
    apply.assert_not_called()
    assert "BLOCKED" in capsys.readouterr().out


def test_main_returns_nonzero_if_any_delete_failed(tmp_path: Path):
    with (
        patch.object(psb, "build_report", return_value=[]),
        patch.object(psb, "print_report"),
        patch.object(psb, "apply_deletions", return_value=(0, 1)),
    ):
        assert psb.main(["--apply", "--repo", str(tmp_path)]) != 0


def test_apply_preview_does_not_claim_an_unattempted_deletion(capsys):
    info = _classify(_mk("codex/finished"))
    psb.print_report([info], apply=True, prune_local=False, list_all=True)
    assert "[deleted]" not in capsys.readouterr().out


def _hygiene_workflow(relative="FHD/.github/workflows/pr-hygiene.yml"):
    import yaml

    return yaml.safe_load(
        (Path(__file__).resolve().parents[3] / relative).read_text(encoding="utf-8")
    )


@pytest.mark.parametrize(
    "relative",
    ["FHD/.github/workflows/pr-hygiene.yml", ".github/workflows/fhd-pr-hygiene.yml"],
)
def test_scheduled_hygiene_has_read_only_permissions_and_cannot_apply_cleanup(relative):
    config = _hygiene_workflow(relative)
    permissions = [config["permissions"]]
    permissions.extend(job.get("permissions", {}) for job in config["jobs"].values())
    for grant in permissions:
        assert isinstance(grant, dict)
        assert all(level in {"read", "none"} for level in grant.values())
    for job in config["jobs"].values():
        for step in job["steps"]:
            command = step.get("run", "")
            assert "--apply" not in command
            assert "gh pr close" not in command
            assert '"DELETE"' not in command and '"PATCH"' not in command
            assert "git push" not in command
    assert config["jobs"] == _hygiene_workflow()["jobs"]


def _hygiene_responses():
    pulls = [
        {
            "number": number,
            "state": "open",
            "draft": number % 2 == 0,
            "head": {
                "ref": f"codex/task-{number}",
                "sha": HEAD_SHA,
                "repo": {"id": 123, "full_name": REPOSITORY},
            },
            "base": {
                "ref": "main",
                "sha": MAIN_SHA,
                "repo": {"id": 123, "full_name": REPOSITORY},
            },
            "updated_at": "2026-11-30T10:00:00Z",
        }
        for number in range(1, 102)
    ]
    main = {"name": "main", "commit": {"sha": MAIN_SHA}}
    branches = [
        {"name": "main", "protected": True, "commit": {"sha": MAIN_SHA}},
        *(
            {"name": pull["head"]["ref"], "protected": False, "commit": {"sha": HEAD_SHA}}
            for pull in pulls
        ),
    ]
    branch_pages = [branches[:100], branches[100:]]
    prefix = f"repos/{REPOSITORY}"
    replies = [
        {"path": f"{prefix}/branches/main", "body": main},
        {"path": f"{prefix}/pulls?state=open&per_page=100", "body": [pulls[:100], pulls[100:]]},
        {
            "path": f"{prefix}/branches?per_page=100",
            "body": branch_pages,
        },
        {"path": f"{prefix}/pulls?state=open&per_page=100", "body": [pulls[:100], pulls[100:]]},
        {"path": f"{prefix}/branches?per_page=100", "body": branch_pages},
        {"path": f"{prefix}/branches/main", "body": main},
    ]
    # Replies are independent observations; changing one cannot change the others.
    return json.loads(json.dumps(replies))


def _run_hygiene(tmp_path: Path, responses):
    fixture = tmp_path / "responses.json"
    fixture.write_text(json.dumps(responses), encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "gh"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['PRUNE_TEST_FIXTURES'])\n"
        "calls = root / 'calls.jsonl'\n"
        "history = calls.read_text().splitlines() if calls.exists() else []\n"
        "replies = json.loads((root / 'responses.json').read_text())\n"
        "args = sys.argv[1:]\n"
        "same_route = [r for r in replies if r['path'] == args[-1]]\n"
        "seen = sum(json.loads(call)[-1] == args[-1] for call in history)\n"
        "reply = same_route[seen]\n"
        "assert args[0] == 'api' and args[-1] == reply['path'], args\n"
        "assert not any(arg in args for arg in ['-X', '--method', '--input', '--field']), args\n"
        "if '?' in reply['path']:\n"
        "    assert '--paginate' in args and '--slurp' in args, args\n"
        "with calls.open('a') as stream:\n"
        "    stream.write(json.dumps(args) + '\\n')\n"
        "sys.stdout.write(reply.get('raw', json.dumps(reply.get('body'))))\n"
        "raise SystemExit(reply.get('code', 0))\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    job = next(iter(_hygiene_workflow()["jobs"].values()))
    shell = next(step["run"] for step in job["steps"] if "run" in step)
    completed = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", shell],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=20,
        env={
            **os.environ,
            "PATH": f"{bindir}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
            "PRUNE_TEST_FIXTURES": str(tmp_path),
            "GH_TOKEN": "local-fixture-only",
        },
    )
    return completed, tmp_path / "pr-hygiene"


def test_actual_hygiene_shell_keeps_all_101_prs_without_authorizing_retirement(tmp_path: Path):
    completed, evidence = _run_hygiene(tmp_path, _hygiene_responses())
    assert completed.returncode == 0, completed.stderr
    report = json.loads((evidence / "observation.json").read_text(encoding="utf-8"))
    assert report["status"] == "PASS"
    assert report["open_pr_count"] == 101
    assert report["main_sha"] == MAIN_SHA
    assert report["retirement_authorized"] is False
    assert len((tmp_path / "calls.jsonl").read_text().splitlines()) == 6
    assert json.loads((evidence / "open-prs-before.json").read_text())[1][0]["number"] == 101


@pytest.mark.parametrize(
    "change",
    [
        "main-sha",
        "pr-head-sha",
        "pr-base-sha",
        "pr-head-ref",
        "pr-membership",
        "duplicate-pr",
        "duplicate-branch",
        "malformed-pages",
        "invalid-json",
        "api-failure",
        "empty-branches",
        "missing-head",
        "main-contradiction",
        "branch-only-movement",
    ],
)
def test_actual_hygiene_shell_blocks_incomplete_or_changed_inventory(change, tmp_path: Path):
    responses = _hygiene_responses()
    if change == "main-sha":
        responses[5]["body"]["commit"]["sha"] = "c" * 40
    elif change == "pr-head-sha":
        responses[3]["body"][0][0]["head"]["sha"] = "c" * 40
    elif change == "pr-base-sha":
        responses[3]["body"][0][0]["base"]["sha"] = "c" * 40
    elif change == "pr-head-ref":
        responses[3]["body"][0][0]["head"]["ref"] = "codex/replacement"
    elif change == "pr-membership":
        responses[3]["body"][1] = []
    elif change == "duplicate-pr":
        responses[1]["body"][1].append(responses[1]["body"][0][0])
    elif change == "duplicate-branch":
        responses[2]["body"][0].append(responses[2]["body"][0][0])
    elif change == "malformed-pages":
        responses[1]["body"] = [{"message": "not a slurped page"}]
    elif change == "invalid-json":
        responses[1]["raw"] = '{"truncated":'
    elif change == "api-failure":
        responses[2]["code"] = 1
    elif change == "empty-branches":
        responses[2]["body"] = responses[4]["body"] = [[]]
    elif change == "missing-head":
        responses[2]["body"][0].pop(1)
        responses[4]["body"][0].pop(1)
    elif change == "main-contradiction":
        responses[2]["body"][0][0]["commit"]["sha"] = "c" * 40
        responses[4]["body"][0][0]["commit"]["sha"] = "c" * 40
    else:
        responses[4]["body"][0][1]["commit"]["sha"] = "c" * 40
    completed, evidence = _run_hygiene(tmp_path, responses)
    assert completed.returncode != 0, completed.stdout
    assert "BLOCKED" in completed.stdout + completed.stderr
    report_path = evidence / "observation.json"
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["status"] == "BLOCKED"
        assert report["retirement_authorized"] is False


def test_hygiene_does_not_require_a_fork_head_in_local_branches(tmp_path: Path):
    responses = _hygiene_responses()
    for index in (1, 3):
        responses[index]["body"][0][0]["head"]["repo"] = {"id": 456, "full_name": "outside/fork"}
        responses[index]["body"][0][0]["head"]["ref"] = "fork-only"
    completed, evidence = _run_hygiene(tmp_path, responses)
    assert completed.returncode == 0, completed.stderr
    report = json.loads((evidence / "observation.json").read_text())
    assert report["status"] == "PASS" and report["retirement_authorized"] is False


def _git_api_snapshot(heads: dict[str, str], *, protected: bool = False):
    rows = [
        {"name": name, "commit": {"sha": sha}, "protected": name == "main" or protected}
        for name, sha in sorted(heads.items())
    ]

    def read(args, cwd):
        route = args[0]
        prefix = f"repos/{REPOSITORY}"
        if route == prefix:
            return {"full_name": REPOSITORY, "default_branch": "main"}
        if route.startswith(f"{prefix}/branches?per_page=100&page="):
            page = int(route.rsplit("=", 1)[1])
            return rows[(page - 1) * 100 : page * 100]
        if route == f"{prefix}/branches/codex%2Ffinished":
            return next(row for row in rows if row["name"] == "codex/finished")
        if route == f"{prefix}/compare/{heads['codex/finished']}...{heads['main']}":
            return {
                "status": "ahead",
                "base_commit": {"sha": heads["codex/finished"]},
                "merge_base_commit": {"sha": heads["codex/finished"]},
                "behind_by": 0,
            }
        raise AssertionError(f"unexpected read: {route}")

    return read


def test_branch_inventory_reads_more_than_100_live_refs_without_fetching(git_branches):
    checkout, origin, old, main = git_branches
    for number in range(129):
        _git(origin, "update-ref", f"refs/heads/codex/other-{number}", old)
    heads = psb.remote_heads(checkout)
    tracking_before = _git(checkout, "for-each-ref", "--format=%(refname) %(objectname)")
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb, "_github_json", side_effect=_git_api_snapshot(heads)),
        patch.object(psb, "run_git", wraps=psb.run_git) as git_calls,
    ):
        repository, default, observed_main, branches = psb._fresh_branches(checkout)
    assert (repository, default, observed_main) == (REPOSITORY, "main", main)
    assert len(branches) == 131
    assert {name: value[0] for name, value in branches.items()} == heads
    assert all(
        call.args[0][0] not in {"fetch", "push", "update-ref"} for call in git_calls.call_args_list
    )
    assert _git(checkout, "for-each-ref", "--format=%(refname) %(objectname)") == tracking_before


def test_missing_new_remote_object_blocks_instead_of_fetching_or_using_stale_ref(git_branches):
    checkout, origin, old, _ = git_branches
    tree = _git(origin, "rev-parse", f"{old}^{{tree}}")
    newer = _git(
        origin,
        "-c",
        "user.name=Prune contract test",
        "-c",
        "user.email=prune@example.invalid",
        "commit-tree",
        tree,
        "-p",
        old,
        "-m",
        "only exists in remote",
    )
    _git(origin, "update-ref", "refs/heads/codex/finished", newer, old)
    heads = psb.remote_heads(checkout)
    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb, "_github_json", side_effect=_git_api_snapshot(heads)),
        patch.object(psb, "run_git", wraps=psb.run_git) as git_calls,
        pytest.raises(psb.PruneBlocked),
    ):
        psb._fresh_branches(checkout)
    assert all(call.args[0][0] != "fetch" for call in git_calls.call_args_list)
    assert _git(checkout, "rev-parse", "refs/remotes/origin/codex/finished") == old
    assert psb.run_git(["cat-file", "-e", f"{newer}^{{commit}}"], cwd=checkout).returncode != 0
    assert _git(origin, "rev-parse", "refs/heads/codex/finished") == newer


@pytest.mark.parametrize("change", ["head", "main", "head-during-read", "base-pr", "protected"])
def test_live_revalidation_blocks_changed_heads_or_new_pr_dependency(change, git_branches):
    checkout, origin, old, main = git_branches
    candidate = _git_candidate(old, main)
    original_heads = psb.remote_heads(checkout)
    real_heads = psb.remote_heads
    read_count = 0
    if change == "head":
        _git(origin, "update-ref", "refs/heads/codex/finished", main, old)
    elif change == "main":
        _git(origin, "update-ref", "refs/heads/main", old, main)

    def read_heads(cwd):
        nonlocal read_count
        read_count += 1
        if change == "head-during-read" and read_count == 2:
            _git(origin, "update-ref", "refs/heads/codex/finished", main, old)
        return real_heads(cwd)

    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(
            psb,
            "_github_json",
            side_effect=_git_api_snapshot(original_heads, protected=change == "protected"),
        ),
        patch.object(psb, "remote_heads", side_effect=read_heads),
        patch.object(
            psb,
            "list_open_pr_branches",
            return_value={candidate.name} if change == "base-pr" else set(),
        ),
        pytest.raises(psb.PruneBlocked),
    ):
        psb.revalidate_candidate(candidate, checkout)
    assert "codex/finished" in real_heads(checkout)
    assert _git(checkout, "rev-parse", "refs/heads/codex/finished") == old


@pytest.mark.parametrize("failure", ["truncated", "duplicate", "api-unavailable"])
def test_branch_api_cannot_override_complete_remote_inventory(failure, git_branches):
    checkout, _, _, _ = git_branches
    heads = psb.remote_heads(checkout)
    read = _git_api_snapshot(heads)

    def broken_read(args, cwd):
        result = read(args, cwd)
        if "branches?" in args[0]:
            if failure == "api-unavailable":
                raise psb.PruneBlocked("GitHub unavailable")
            return result[:1] if failure == "truncated" else [result[0], result[0]]
        return result

    with (
        patch.object(psb, "_origin_repository", return_value=REPOSITORY),
        patch.object(psb, "_github_json", side_effect=broken_read),
        pytest.raises(psb.PruneBlocked),
    ):
        psb._fresh_branches(checkout)
    assert psb.remote_heads(checkout) == heads


def test_origin_fetch_and_push_repository_mismatch_is_blocked(git_branches):
    checkout, _, _, _ = git_branches
    _git(checkout, "remote", "set-url", "origin", f"https://github.com/{REPOSITORY}.git")
    _git(checkout, "remote", "set-url", "--push", "origin", "git@github.com:other/repository.git")
    with pytest.raises(psb.PruneBlocked):
        psb._origin_repository(checkout)


def test_pr_reads_resolve_origin_even_if_gh_repo_targets_other_repository(
    git_branches, monkeypatch
):
    checkout, _, _, _ = git_branches
    _git(checkout, "remote", "set-url", "origin", f"https://github.com/{REPOSITORY}.git")
    monkeypatch.setenv("GH_REPO", "other/repository")
    assert psb._origin_repository(checkout) == REPOSITORY
