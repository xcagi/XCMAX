# mypy: disable-error-code="index"
"""Path guards and post-apply verification for employee change requests."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from modstore_server.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _guard_under_workspace(workspace_root: str, path: str) -> Optional[str]:
    """Reject traversal and symlinks, including links within the workspace."""
    root_path = Path(os.path.abspath(workspace_root))
    try:
        if root_path.is_symlink():
            return None
        root = str(root_path.parent.resolve() / root_path.name)
        relative = os.path.relpath(os.path.abspath(os.path.join(root_path, path)), root_path)
        resolved = os.path.abspath(os.path.join(root, relative))
        if os.path.commonpath((root, resolved)) != root:
            return None
        if any(part.is_symlink() for part in (Path(resolved), *Path(resolved).parents)):
            return None
    except (OSError, ValueError):
        return None
    return resolved


@contextmanager
def _workspace_fd(root: str, path: str, *, write: bool = False, directory: bool = False):
    """Anchor every component to an open directory; never follow a replaced link."""
    target = _guard_under_workspace(root, path)
    if target is None or not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise OSError("workspace isolation unavailable or path rejected")
    parts = Path(target).parts[1:]
    fd = os.open(os.path.sep, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for index, part in enumerate(parts):
            final = index == len(parts) - 1
            if write and (not final or directory):
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            flags = os.O_NOFOLLOW | os.O_NONBLOCK
            flags |= (
                (os.O_WRONLY | os.O_CREAT) if write and final and not directory else os.O_RDONLY
            )
            if not final or directory:
                flags |= os.O_DIRECTORY
            child = os.open(part, flags, 0o600, dir_fd=fd)
            os.close(fd)
            fd = child
        if not directory and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("workspace target must be a regular file")
        yield fd
    finally:
        os.close(fd)


class ChangeConflict(ValueError):
    """The observed file no longer matches the reviewed proposal's baseline."""


class ChangeWriteUnconfirmed(OSError):
    """A replacement may have happened; reconciliation, never replay, is required."""


def _fingerprint_fd(fd: int, target: str) -> Dict[str, Any]:
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("change target must be a regular file")
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while chunk := os.read(fd, 1024 * 1024):
        digest.update(chunk)
    after = os.fstat(fd)
    attrs = (
        "st_dev",
        "st_ino",
        "st_size",
        "st_mtime_ns",
        "st_ctime_ns",
        "st_mode",
        "st_uid",
        "st_gid",
    )
    if any(getattr(before, name) != getattr(after, name) for name in attrs):
        raise ChangeConflict("file changed while its baseline was being read")
    return {
        "schema": 1,
        "target": target,
        "exists": True,
        "sha256": digest.hexdigest(),
        "size": after.st_size,
        "mode": stat.S_IMODE(after.st_mode),
        "uid": after.st_uid,
        "gid": after.st_gid,
        "device": after.st_dev,
        "inode": after.st_ino,
        "mtime_ns": after.st_mtime_ns,
        "ctime_ns": after.st_ctime_ns,
    }


def _directory_baseline(workspace_root: str, target: str) -> List[Dict[str, Any]]:
    """Bind an absent file to its original workspace and every existing parent."""
    root = os.path.abspath(workspace_root)
    parts = Path(target).parent.relative_to(root).parts
    result = []
    with _workspace_fd(workspace_root, ".", directory=True) as root_fd:
        fd = os.dup(root_fd)
        current = root
        try:
            for part in (None, *parts):
                if part is not None:
                    try:
                        child = os.open(
                            part,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=fd,
                        )
                    except FileNotFoundError:
                        break
                    os.close(fd)
                    fd = child
                    current = str(Path(current) / part)
                identity = os.fstat(fd)
                result.append(
                    {
                        "path": current,
                        "device": identity.st_dev,
                        "inode": identity.st_ino,
                        "uid": identity.st_uid,
                        "gid": identity.st_gid,
                        "mode": stat.S_IMODE(identity.st_mode),
                    }
                )
        finally:
            os.close(fd)
    return result


def file_baseline(workspace_root: str, path: str) -> Dict[str, Any]:
    """Capture the actual worktree, including uncommitted edits, through openat."""
    target = _guard_under_workspace(workspace_root, path)
    if target is None:
        raise ValueError("path outside workspace or symlink")
    directories = _directory_baseline(workspace_root, target)
    try:
        with _workspace_fd(workspace_root, path) as fd:
            result = _fingerprint_fd(fd, target)
    except FileNotFoundError:
        result = {"schema": 1, "target": target, "exists": False}
    if _directory_baseline(workspace_root, target) != directories:
        raise ChangeConflict("workspace directory changed while capturing file evidence")
    return {**result, "directories": directories}


def validate_file_baseline(baseline: Any, target: str) -> Dict[str, Any]:
    if not isinstance(baseline, dict) or baseline.get("schema") != 1:
        raise ValueError("missing verifiable original file baseline; resubmit for review")
    if baseline.get("target") != target or type(baseline.get("exists")) is not bool:
        raise ValueError("file baseline identity does not match the change target")
    directories = baseline.get("directories")
    if (
        not isinstance(directories, list)
        or not directories
        or any(
            not isinstance(item, dict)
            or not isinstance(item.get("path"), str)
            or any(
                type(item.get(key)) is not int or item[key] < 0
                for key in ("device", "inode", "uid", "gid", "mode")
            )
            for item in directories
        )
    ):
        raise ValueError("original workspace directory identity unavailable; resubmit for review")
    if baseline["exists"]:
        digest = baseline.get("sha256")
        keys = ("size", "mode", "uid", "gid", "device", "inode", "mtime_ns", "ctime_ns")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
            or any(type(baseline.get(k)) is not int or baseline[k] < 0 for k in keys)
        ):
            raise ValueError("incomplete original file baseline; resubmit for review")
    return baseline


def read_baseline_text(workspace_root: str, path: str, baseline: dict) -> str:
    """Return the full original text only when it matches captured file evidence."""
    if not baseline["exists"]:
        if file_baseline(workspace_root, path) != baseline:
            raise ChangeConflict("target appeared while capturing the proposal")
        return ""
    with _workspace_fd(workspace_root, path) as fd:
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read()
        if (
            hashlib.sha256(raw).hexdigest() != baseline["sha256"]
            or _fingerprint_fd(fd, baseline["target"])
            != {k: v for k, v in baseline.items() if k != "directories"}
            or _directory_baseline(workspace_root, baseline["target"]) != baseline["directories"]
        ):
            raise ChangeConflict("target changed while capturing the proposal")
        return raw.decode("utf-8")


def git_workspace_baseline(workspace_root: str, path: str) -> Dict[str, Any]:
    """Distinguish a confirmed non-Git workspace from an unavailable Git baseline."""

    def git(*args: str):
        return subprocess.run(
            ["git", "-C", workspace_root, *args],
            capture_output=True,
            timeout=15,
            shell=False,
        )

    top = git("rev-parse", "--show-toplevel")
    if top.returncode:
        if top.returncode == 128 and b"not a git repository" in top.stderr.lower():
            return {"kind": "none"}
        raise ValueError("Git workspace identity unavailable")
    root = Path(os.fsdecode(top.stdout).strip()).resolve()
    target = _guard_under_workspace(workspace_root, path)
    if target is None:
        raise ValueError("invalid Git change target")
    relative = str(Path(target).relative_to(root))
    head = git("rev-parse", "--verify", "HEAD^{commit}")
    index = git("ls-files", "--stage", "--", str(Path(target)))
    if head.returncode or index.returncode:
        raise ValueError("Git HEAD or target index baseline unavailable")
    return {
        "kind": "git",
        "root": str(root),
        "path": relative,
        "head_sha": head.stdout.decode("ascii").strip(),
        "index": index.stdout.decode("utf-8"),
    }


@contextmanager
def locked_change_target(workspace_root: str, path: str, baseline: dict):
    """Serialize cooperating CR processes on this directory on a local filesystem.

    This is not a cross-node lease or a lock against arbitrary editors. The
    baseline is checked again immediately before rename to narrow that boundary.
    """
    import fcntl

    target = _guard_under_workspace(workspace_root, path)
    if target is None:
        raise ValueError("path outside workspace or symlink")
    if file_baseline(workspace_root, path) != baseline:
        raise ChangeConflict("target or its original workspace directory changed")
    parent = str(Path(target).parent)
    with _workspace_fd(workspace_root, parent, write=True, directory=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            prepared = file_baseline(workspace_root, path)
            original_dirs = baseline["directories"]
            if prepared["directories"][: len(original_dirs)] != original_dirs or {
                k: v for k, v in prepared.items() if k != "directories"
            } != {k: v for k, v in baseline.items() if k != "directories"}:
                raise ChangeConflict("target or directory identity changed before the lock")
            # Only newly created intermediate directories extend the captured
            # identity; existing ancestors and all original file bytes must match.
            yield fd, Path(target).name, prepared
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def _baseline_at(parent_fd: int, name: str, target: str, workspace_root: str) -> Dict[str, Any]:
    directories = _directory_baseline(workspace_root, target)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    except FileNotFoundError:
        return {
            "schema": 1,
            "target": target,
            "exists": False,
            "directories": directories,
        }
    try:
        return {**_fingerprint_fd(fd, target), "directories": directories}
    finally:
        os.close(fd)


def replace_reviewed_file(
    parent_fd: int,
    name: str,
    content: str,
    baseline: dict,
    *,
    workspace_root: str,
) -> Dict[str, Any]:
    """Compare twice, atomically replace a private inode, then read back evidence."""
    target = str(baseline["target"])

    def assert_parent_current():
        with _workspace_fd(workspace_root, str(Path(target).parent), directory=True) as current:
            before, after = os.fstat(parent_fd), os.fstat(current)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise ChangeConflict("target parent moved or was replaced")

    assert_parent_current()
    if _baseline_at(parent_fd, name, target, workspace_root) != baseline:
        raise ChangeConflict("target changed since submission; retain current work and resubmit")
    raw = content.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    temporary = ".xcmax-cr-" + uuid.uuid4().hex + ".tmp"
    replacement_attempted = False
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=parent_fd,
    )
    try:
        with os.fdopen(os.dup(fd), "wb") as stream:
            stream.write(raw)
            stream.flush()
        if baseline["exists"]:
            current = os.fstat(fd)
            if (current.st_uid, current.st_gid) != (baseline["uid"], baseline["gid"]):
                os.fchown(fd, baseline["uid"], baseline["gid"])
            os.fchmod(fd, baseline["mode"])
        os.fsync(fd)
        assert_parent_current()
        if _baseline_at(parent_fd, name, target, workspace_root) != baseline:
            raise ChangeConflict("target changed during preparation; no replacement made")
        replacement_attempted = True
        os.replace(temporary, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
        assert_parent_current()
        receipt = _baseline_at(parent_fd, name, target, workspace_root)
        if receipt.get("sha256") != digest or receipt.get("size") != len(raw):
            raise ChangeWriteUnconfirmed("replacement readback differs; reconciliation required")
        return receipt
    except (OSError, ChangeConflict) as exc:
        if replacement_attempted:
            raise ChangeWriteUnconfirmed("replacement outcome unconfirmed; do not replay") from exc
        raise
    finally:
        os.close(fd)
        try:
            os.unlink(temporary, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception("unable to remove private CR staging file %s", temporary)


def _git_suggestions(
    change_request_id: int,
    rel_repo_path: str,
    *,
    git_branch: str = "",
    staged_commit: str = "",
) -> List[str]:
    """返回管理员可以拷贝执行的 git 命令清单。

    若 ``git_branch`` 已落地（``cr_git_pipeline`` 成功），则返回基于该分支的真实
    合并 / PR 命令；否则退回到旧的"自己 checkout 一条分支"的建议。
    """
    rp = (rel_repo_path or "").replace("\\", "/").strip()
    if git_branch:
        cmds = [
            f"# 该 CR 已暂存到分支 {git_branch} (staged_commit={staged_commit[:10] or 'n/a'})",
            f"git fetch . refs/heads/{git_branch}:refs/heads/{git_branch}  # no-op if already local",
            f"git merge --no-ff {git_branch} -m 'merge CR-{change_request_id}'",
            "git push origin HEAD",
        ]
        return cmds
    return [
        f"git checkout -b chore/employee-cr-{change_request_id}",
        f"git add -- {rp}" if rp else "git add -p",
        f'git commit -m "chore: apply employee change request {change_request_id}"',
        "# gh pr create --fill",
    ]


def _maybe_run_post_apply_pytest(repo_root: Path) -> Dict[str, Any]:
    raw = (os.environ.get("MODSTORE_POST_APPLY_PYTEST") or "").strip().lower()
    if raw not in ("1", "true", "yes", "on"):
        return {"ran": False}
    tests_dir = repo_root / "MODstore_deploy" / "tests"
    if not tests_dir.is_dir():
        return {"ran": False, "reason": "MODstore_deploy/tests not found"}
    try:
        timeout = float(os.environ.get("MODSTORE_POST_APPLY_PYTEST_TIMEOUT", "300"))
    except ValueError:
        timeout = 300.0
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(tests_dir), "-q", "--tb=no", "-x"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
    )
    out = (proc.stdout or "")[-12_000:]
    err = (proc.stderr or "")[-4000:]
    return {
        "ran": True,
        "exit_code": int(proc.returncode),
        "stdout_tail": out,
        "stderr_tail": err,
        "ok": proc.returncode == 0,
    }


def _maybe_run_post_apply_consistency(
    repo_root: Path,
    *,
    change_request_id: int = 0,
    source_employee_id: str = "",
) -> Dict[str, Any]:
    raw = (os.environ.get("MODSTORE_POST_APPLY_CONSISTENCY", "1") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return {"ran": False}
    try:
        from modstore_server.tools.doc_consistency_checker import (
            run_full_consistency_check,
        )

        out = run_full_consistency_check(
            repo_root,
            publish_event=False,
            source="change_request_verify",
            source_ref=f"cr-{int(change_request_id or 0)}:{(source_employee_id or '')[:128]}",
            trigger_autofix=False,
        )
    except TypeError:
        # 兼容旧签名
        from modstore_server.tools.doc_consistency_checker import (
            run_full_consistency_check,
        )

        out = run_full_consistency_check(repo_root)
    except RECOVERABLE_ERRORS as exc:
        return {"ran": True, "ok": False, "error": str(exc)[:500]}

    issues = out.get("issues") if isinstance(out.get("issues"), list) else []
    sample = []
    for it in issues[:30]:
        if not isinstance(it, dict):
            continue
        sample.append(
            {
                "employee": str(it.get("employee") or ""),
                "type": str(it.get("type") or ""),
                "severity": str(it.get("severity") or ""),
                "description": str(it.get("description") or "")[:300],
            }
        )
    total_errors = int(out.get("total_errors") or 0)
    total_issues = int(out.get("total_issues") or 0)
    return {
        "ran": True,
        "ok": total_errors == 0,
        "status": str(out.get("status") or ""),
        "total_errors": total_errors,
        "total_issues": total_issues,
        "issues_sample": sample,
    }



def _verify_file_bound_narrow_ci(
    repo_root: Path,
    *,
    repo_relative_path: str,
    workspace_root: str,
    workspace_path: str,
    file_receipt: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Only an executed check against the exact persisted file may certify a CR."""
    denied: Dict[str, Any] = {"name": "file_bound_narrow_ci", "ok": False}
    if (
        not repo_relative_path
        or not workspace_root
        or not workspace_path
        or not isinstance(file_receipt, dict)
        or file_receipt.get("exists") is not True
    ):
        return {**denied, "reason": "exact file receipt or source path missing"}
    try:
        relative = Path(repo_relative_path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("invalid bound verification path")
        if Path(file_receipt.get("target") or "") != repo_root / relative:
            raise ValueError("source path does not match persisted file receipt")
        if file_baseline(workspace_root, workspace_path) != file_receipt:
            raise ChangeConflict("file changed before bound post-apply verification")
        actual_content = read_baseline_text(
            workspace_root, workspace_path, file_receipt
        )
        digest = hashlib.sha256(actual_content.encode("utf-8")).hexdigest()
        if digest != file_receipt.get("sha256"):
            raise ChangeConflict("readback digest differs from applied receipt")

        from modstore_server.cr_narrow_ci import run_narrow_ci_validation

        report = run_narrow_ci_validation(
            repo_relative_path, actual_content, project_root=str(repo_root)
        )
        steps = report.get("steps") if isinstance(report, dict) else None
        steps = steps if isinstance(steps, list) else []
        executed = [
            step.get("step")
            for step in steps
            if isinstance(step, dict)
            and step.get("ok") is True
            and step.get("skipped") is not True
            and isinstance(step.get("step"), str)
        ]
        # The current narrow runner has real syntax validation only for Python.
        # A skipped/disabled/all-placeholder chain cannot certify other formats.
        successful = (
            isinstance(report, dict)
            and report.get("ok") is True
            and report.get("skipped") is not True
            and relative.suffix == ".py"
            and "py_compile" in executed
            and all(
                isinstance(step, dict)
                and (step.get("skipped") is True or step.get("ok") is True)
                for step in steps
            )
        )
        if file_baseline(workspace_root, workspace_path) != file_receipt:
            raise ChangeConflict("file changed during bound post-apply verification")
        return {
            **denied,
            "ok": bool(successful),
            "reason": "" if successful else "no applicable executed source-bound check",
            "path": repo_relative_path,
            "file_sha256": digest,
            "executed_steps": executed,
            "steps": steps,
        }
    except (OSError, ValueError, UnicodeError) as exc:
        return {**denied, "reason": str(exc)[:500]}


def _run_post_apply_verification(
    repo_root: Path,
    *,
    change_request_id: int,
    source_employee_id: str,
    repo_relative_path: str = "",
    workspace_root: str = "",
    workspace_path: str = "",
    file_receipt: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    narrow_out = _verify_file_bound_narrow_ci(
        repo_root,
        repo_relative_path=repo_relative_path,
        workspace_root=workspace_root,
        workspace_path=workspace_path,
        file_receipt=file_receipt,
    )
    pytest_out = _maybe_run_post_apply_pytest(repo_root)
    consistency_out = _maybe_run_post_apply_consistency(
        repo_root,
        change_request_id=change_request_id,
        source_employee_id=source_employee_id,
    )
    checks: List[Dict[str, Any]] = [narrow_out]
    if pytest_out.get("ran"):
        checks.append(
            {
                "name": "pytest",
                "ok": bool(pytest_out.get("ok")),
                "error": str(pytest_out.get("stderr_tail") or "")[:400],
            }
        )
    if consistency_out.get("ran"):
        checks.append(
            {
                "name": "consistency",
                "ok": bool(consistency_out.get("ok")),
                "error": str(consistency_out.get("error") or "")[:400],
            }
        )
    failed = [c for c in checks if not bool(c.get("ok"))]
    reason = "no verification checks ran" if not checks else ""
    if failed:
        reason = "failed: " + ", ".join(str(c.get("name") or "?") for c in failed)
    return {
        "ok": bool(checks) and len(failed) == 0,
        "checks": checks,
        "failed_checks": failed,
        "reason": reason,
        "pytest": pytest_out,
        "consistency": consistency_out,
        "narrow_ci": narrow_out,
    }


def _request_post_apply_self_repair(
    *,
    change_request_id: int,
    source_employee_id: str,
    repo_relative_path: str,
    verify_out: Dict[str, Any],
) -> Dict[str, Any]:
    src = str(source_employee_id or "").strip()
    if not src:
        return {"ok": False, "reason": "source employee empty"}
    try:
        from modstore_server.employee_autonomy_service import create_employee_suggestion

        detail = (
            f"CR-{change_request_id} 已落盘，但后置验证失败。\n"
            f"失败项：{', '.join(str(x.get('name') or '') for x in (verify_out.get('failed_checks') or [])) or 'unknown'}\n"
            f"路径：{repo_relative_path}\n"
            f"请自行修复并重新提交 CR。\n\n"
            f"verify={json.dumps(verify_out, ensure_ascii=False)[:12000]}"
        )
        out = create_employee_suggestion(
            source_employee_id="cr-verifier",
            summary=f"CR-{change_request_id} 后置验证失败，回流给 {src}",
            detail=detail,
            payload={
                "kind": "change_request_verify_failed",
                "change_request_id": int(change_request_id),
                "employee_id": src,
                "repo_relative_path": (repo_relative_path or "")[:500],
                "verify": verify_out,
                "target_employee_ids": [src],
            },
            target_employee_ids=[src],
            kind="change_request_verify_failed",
            risk_level="low",
            emit_event=True,
            auto_dispatch=True,
        )
        return out if isinstance(out, dict) else {"ok": False, "reason": "invalid result"}
    except RECOVERABLE_ERRORS as exc:
        logger.exception("request post-apply self repair failed for CR %d", change_request_id)
        return {"ok": False, "error": str(exc)[:500]}
