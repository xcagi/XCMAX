"""CR ⇄ git 分支管线（plumbing-only，不动用户工作树）。

将 ``EmployeeChangeRequest`` 与本地 git 仓库一一对应：

- 创建 CR 时：用 git plumbing 将文件内容暂存到一条以员工 ID 命名的分支
  ``employees/<source_employee_id>/cr-<id>``，**不修改当前 HEAD / 工作树 / 索引**。
- 已有分支只允许复用相同请求的原提交；新分支使用 Git 原子条件创建。
- 落地 CR 不再提交共享工作树；源码集成交给既有统一入口。
- 可选 ``gh pr create`` 由环境变量门控，只创建带 ``hold-merge`` 的候选。

本模块只依赖 ``git`` 与 ``gh`` 二进制；若仓库不可用（不是 git 工作树），所有
公开函数都返回 ``{"ok": False, "reason": ...}`` 而不抛异常，确保 CR 主流程即使
git 不可用也能继续工作。
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from modstore_server.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _git_branch_enabled() -> bool:
    return os.environ.get("MODSTORE_CR_GIT_BRANCH_ENABLED", "1").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _gh_pr_enabled() -> bool:
    return os.environ.get("MODSTORE_CR_GIT_AUTO_PR", "1").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _branch_prefix() -> str:
    return os.environ.get("MODSTORE_CR_BRANCH_PREFIX", "employees").strip().strip("/")


def _safe_segment(value: str) -> str:
    """git ref 段安全化：只保留 ascii 字母数字和 ``-_.``。"""
    safe = []
    for ch in value or "":
        if ch.isalnum() or ch in ("-", "_", "."):
            safe.append(ch)
    out = "".join(safe).strip("-._") or "unknown"
    return out[:64]


def cr_branch_name(cr_id: int, source_employee_id: str) -> str:
    return f"{_branch_prefix()}/{_safe_segment(source_employee_id)}/cr-{int(cr_id)}"


def _run_git(
    root: str,
    args: list[str],
    *,
    timeout: float = 30.0,
    env_extra: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
        env=env,
    )


def is_git_repo(root: Path) -> bool:
    if not root or not root.exists():
        return False
    try:
        proc = _run_git(str(root), ["rev-parse", "--git-dir"], timeout=5)
        return proc.returncode == 0
    except RECOVERABLE_ERRORS:
        return False


def _hash_object_stdin(root: str, content: str) -> Optional[str]:
    """``git hash-object -w --stdin``：把内容写入对象库，返回 blob sha。"""
    try:
        proc = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=root,
            input=content or "",
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
        )
        if proc.returncode != 0:
            logger.warning("hash-object failed: %s", proc.stderr[:300])
            return None
        return proc.stdout.strip() or None
    except RECOVERABLE_ERRORS:
        logger.exception("hash-object error")
        return None


def stage_file_to_employee_branch(
    cr_id: int,
    source_employee_id: str,
    rel_repo_path: str,
    content: str,
) -> Dict[str, Any]:
    """使用 git plumbing 把 ``content`` 暂存到员工专属分支（不动工作树）。

    步骤（全部基于临时 ``GIT_INDEX_FILE``，绝不污染默认索引）：
      1. ``git rev-parse HEAD`` → base
      2. ``git read-tree base`` 进 tmp index
      3. ``git hash-object -w --stdin`` 写入 blob
      4. ``git update-index --add --cacheinfo 100644,<blob>,<rel>`` 进 tmp index
      5. ``git write-tree`` (tmp index) → tree sha
      6. ``git commit-tree tree -p base -m "stage CR-<id>"`` → commit sha
      7. 已有相同请求复用原提交；否则仅在 ref 不存在时原子创建。

    返回：
      ``{"ok": True, "branch": str, "base_commit": str, "staged_commit": str}``
      或 ``{"ok": False, "reason": str}``。
    """
    if not _git_branch_enabled():
        return {"ok": False, "reason": "MODSTORE_CR_GIT_BRANCH_ENABLED disabled"}

    try:
        from modstore_server.integrations.ops_action_handlers import repo_root

        root = repo_root()
    except RECOVERABLE_ERRORS:
        return {"ok": False, "reason": "repo_root() unavailable"}

    if not is_git_repo(Path(root)):
        return {"ok": False, "reason": "not a git repository"}

    rel = (rel_repo_path or "").replace("\\", "/").lstrip("/").strip()
    if not rel:
        return {"ok": False, "reason": "empty rel_repo_path"}

    root_str = str(root)
    branch = cr_branch_name(int(cr_id), source_employee_id)
    ref = f"refs/heads/{branch}"
    if _run_git(root_str, ["check-ref-format", ref], timeout=5).returncode != 0:
        return {"ok": False, "reason": "invalid CR branch"}

    head = _run_git(root_str, ["rev-parse", "--verify", "HEAD^{commit}"], timeout=10)
    base = head.stdout.strip()
    if head.returncode != 0 or not base:
        return {"ok": False, "reason": "no HEAD commit"}

    blob_sha = _hash_object_stdin(root_str, content)
    if not blob_sha:
        return {"ok": False, "reason": "hash-object failed"}

    tmp_dir = tempfile.mkdtemp(prefix="modstore_cr_idx_")
    tmp_index = os.path.join(tmp_dir, "cr_index")
    env_extra = {"GIT_INDEX_FILE": tmp_index}
    try:
        rt = _run_git(root_str, ["read-tree", base], timeout=15, env_extra=env_extra)
        if rt.returncode != 0:
            return {"ok": False, "reason": f"read-tree failed: {rt.stderr[:200]}"}

        ui = _run_git(
            root_str,
            ["update-index", "--add", "--cacheinfo", f"100644,{blob_sha},{rel}"],
            timeout=15,
            env_extra=env_extra,
        )
        if ui.returncode != 0:
            return {"ok": False, "reason": f"update-index failed: {ui.stderr[:200]}"}

        wt = _run_git(root_str, ["write-tree"], timeout=15, env_extra=env_extra)
        tree_sha = (wt.stdout or "").strip()
        if wt.returncode != 0 or not tree_sha:
            return {"ok": False, "reason": f"write-tree failed: {wt.stderr[:200]}"}
    finally:
        try:
            os.remove(tmp_index)
        except OSError:
            pass
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass

    msg = (
        f"chore(cr): stage CR-{int(cr_id)} from {_safe_segment(source_employee_id)}\n"
        f"\nFile: {rel}\nGenerated by AI employee; pending human review.\n"
    )
    symbolic = _run_git(root_str, ["symbolic-ref", "--quiet", ref], timeout=10)
    if symbolic.returncode != 1 or symbolic.stderr:
        return {"ok": False, "reason": "CR branch is symbolic or unreadable"}
    prior = _run_git(root_str, ["rev-parse", "--verify", "--quiet", ref], timeout=10)
    if prior.returncode not in (0, 1) or prior.stderr:
        return {"ok": False, "reason": "CR branch identity unavailable"}
    if prior.returncode == 0:
        if not prior.stdout.strip():
            return {"ok": False, "reason": "CR branch changed during read"}
        existing = prior.stdout.strip()
        kind = _run_git(root_str, ["cat-file", "-t", existing], timeout=10)
        if kind.returncode != 0 or kind.stdout.strip() != "commit":
            return {"ok": False, "reason": "CR branch does not identify a commit"}
        original = _run_git(root_str, ["cat-file", "commit", existing], timeout=10)
        headers, _, body = original.stdout.partition("\n\n")
        trees = [line[5:] for line in headers.splitlines() if line.startswith("tree ")]
        parents = [line[7:] for line in headers.splitlines() if line.startswith("parent ")]
        if (
            original.returncode != 0
            or trees != [tree_sha]
            or parents != [base]
            or body.rstrip("\n") != msg.rstrip("\n")
        ):
            return {"ok": False, "reason": "existing CR branch requires reconciliation"}
        observed = _run_git(root_str, ["rev-parse", "--verify", ref], timeout=10)
        if observed.returncode != 0 or observed.stdout.strip() != existing:
            return {"ok": False, "reason": "CR branch changed during read"}
        return {
            "ok": True,
            "branch": branch,
            "base_commit": base,
            "staged_commit": existing,
            "no_op": True,
        }

    author_name = os.environ.get("MODSTORE_GIT_AUTHOR_NAME", "MODstore Bot")
    author_email = os.environ.get("MODSTORE_GIT_AUTHOR_EMAIL", "bot@modstore.local")
    ct = _run_git(
        root_str,
        ["commit-tree", tree_sha, "-p", base, "-m", msg],
        timeout=15,
        env_extra={
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        },
    )
    commit_sha = (ct.stdout or "").strip()
    if ct.returncode != 0 or not commit_sha:
        return {"ok": False, "reason": f"commit-tree failed: {ct.stderr[:200]}"}

    ur = _run_git(
        root_str, ["update-ref", "--no-deref", ref, commit_sha, "0" * len(base)], timeout=10
    )
    if ur.returncode != 0:
        return {"ok": False, "reason": f"update-ref failed: {ur.stderr[:200]}"}
    observed = _run_git(root_str, ["rev-parse", "--verify", ref], timeout=10)
    if observed.returncode != 0 or observed.stdout.strip() != commit_sha:
        return {"ok": False, "reason": "CR branch changed after creation"}

    logger.info("cr_git_pipeline: change request staged")
    return {
        "ok": True,
        "branch": branch,
        "base_commit": base,
        "staged_commit": commit_sha,
    }


def commit_cr_apply(
    cr_id: int,
    source_employee_id: str,
    rel_repo_path: str,
) -> Dict[str, Any]:
    """保留原调用协议，源码提交等待统一集成，不写当前 HEAD 或默认索引。

    原签名没有批准内容、候选 SHA 或共享施工凭据，不能证明当前文件属于本 CR。
    旧 ``MODSTORE_CR_GIT_APPLY_COMMIT`` 开关不再授予共享工作树的提交权限。
    """
    return {"ok": False, "blocked": True, "reason": "unified_integration_required"}


def maybe_open_pr_for_cr(
    cr_id: int,
    branch: str,
    summary: str = "",
    *,
    risk_level: str = "",
) -> Dict[str, Any]:
    """对 CR 分支自动开 PR（``MODSTORE_CR_GIT_AUTO_PR=1`` + ``gh`` 可用时）。

    只创建 ``ai-employee`` / ``hold-merge`` 候选；风险等级不授予自动合并权。
    创建成功不代表已入统一队列、通过独立核验或已合入主线。
    """
    if not _gh_pr_enabled():
        return {"ok": False, "reason": "MODSTORE_CR_GIT_AUTO_PR disabled"}
    if not branch:
        return {"ok": False, "reason": "no branch"}

    try:
        from modstore_server.integrations.ops_action_handlers import repo_root

        root = repo_root()
    except RECOVERABLE_ERRORS:
        return {"ok": False, "reason": "repo_root() unavailable"}

    base = os.environ.get("MODSTORE_AUTO_PR_BASE_BRANCH", "main").strip() or "main"
    push_remote = os.environ.get("MODSTORE_DEPLOY_PUSH_REMOTE", "origin").strip() or "origin"

    push = _run_git(str(root), ["push", "-u", push_remote, branch], timeout=120)
    if push.returncode != 0:
        return {"ok": False, "reason": f"git push failed: {push.stderr[:200]}"}

    title = f"[AI 员工] CR-{int(cr_id)}：{branch}"
    risk = (risk_level or "").strip().lower()
    risk_emoji = {"low": "🟢", "medium": "🟡", "high": "🔴", "critical": "🚨"}.get(risk, "⚪")
    body = (
        f"**CR id**: {int(cr_id)}\n"
        f"**Branch**: `{branch}`\n"
        f"**Risk level**: {risk_emoji} {risk or 'unknown'}\n\n"
        f"{summary[:4000]}\n\n"
        f"---\n"
        f"_AI 员工 CR 候选；等待统一集成入口核验准确 SHA、审批与 CI，未启用自动合并。_"
    )
    label_args = ["--label", "ai-employee", "--label", "hold-merge"]

    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                base,
                "--title",
                title,
                "--body",
                body,
                "--head",
                branch,
                *label_args,
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
        if proc.returncode != 0:
            return {"ok": False, "reason": (proc.stderr or proc.stdout)[:300]}
        return {
            "ok": True,
            "pr_url": (proc.stdout or "").strip(),
            "auto_merge": False,
        }
    except FileNotFoundError:
        return {"ok": False, "reason": "gh CLI not installed"}
    except RECOVERABLE_ERRORS as exc:
        return {"ok": False, "reason": str(exc)[:300]}


__all__ = [
    "cr_branch_name",
    "is_git_repo",
    "stage_file_to_employee_branch",
    "commit_cr_apply",
    "maybe_open_pr_for_cr",
]
