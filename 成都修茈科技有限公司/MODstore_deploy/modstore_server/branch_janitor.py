"""Discover local branch-retirement candidates without destroying work.

Local ancestry and age are hints, never PR integration or main verification
receipts. The daily orchestrator retains this entry point; actual closure belongs
to the shared engineering lifecycle gate. No ref is deleted, including when a
legacy caller passes ``dry_run=False``.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_CLEAN_PREFIXES = ("cr/", "auto/daily-")
_PROTECTED = {"main", "master", "auto/daily", "HEAD"}


def _git(root: str, args: List[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
    )


def _read(root: str, args: List[str]) -> str:
    result = _git(root, args)
    result.check_returncode()
    return result.stdout.strip()


def _enabled() -> bool:
    return (os.environ.get("MODSTORE_BRANCH_CLEANUP_ENABLED", "1") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _keep_days() -> int:
    try:
        return max(0, int(os.environ.get("MODSTORE_BRANCH_CLEANUP_KEEP_DAYS", "7")))
    except ValueError:
        return 7


def prune_stale_branches(
    root: str,
    *,
    base: str = "",
    push_remote: str = "",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Return read-only candidates and explicit missing-evidence blockers."""
    result: Dict[str, Any] = {
        "ok": True,
        "status": "DISCOVERED",
        "read_only": True,
        "source": "local_git",
        "remote_state": "UNKNOWN",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "deleted_local": [],
        "deleted_remote": [],
        "kept": [],
        "candidates": [],
        "dry_run": dry_run,
    }
    if not _enabled():
        return {**result, "skipped": True, "reason": "MODSTORE_BRANCH_CLEANUP_ENABLED=0"}
    result["keep_days"] = _keep_days()
    cutoff = time.time() - result["keep_days"] * 86400
    try:
        remote = (
            push_remote or os.environ.get("MODSTORE_DEPLOY_PUSH_REMOTE", "origin")
        ).strip() or "origin"
        base_ref = (base or os.environ.get("MODSTORE_AUTO_PR_BASE_BRANCH", "")).strip()
        if not base_ref:
            remote_head = _git(root, ["symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD"])
            if remote_head.returncode not in {0, 1}:
                remote_head.check_returncode()
            base_ref = remote_head.stdout.strip().removeprefix(f"refs/remotes/{remote}/") or "main"
        result["base"] = base_ref
        result["base_sha"] = _read(
            root, ["rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"]
        )
        current = _git(root, ["symbolic-ref", "--quiet", "--short", "HEAD"])
        if current.returncode not in {0, 1}:  # Exit 1 means a detached checkout.
            current.check_returncode()
        listing = _read(
            root,
            [
                "for-each-ref",
                "--format=%(refname:short) %(objectname) %(committerdate:unix)",
                "refs/heads/",
            ],
        )
        for line in listing.splitlines():
            name, head_sha, raw_timestamp = line.split()
            if name in _PROTECTED or name in {base_ref, current.stdout.strip()}:
                continue
            if not name.startswith(_CLEAN_PREFIXES):
                continue
            result["kept"].append(name)
            timestamp = int(raw_timestamp)
            ancestry = _git(root, ["merge-base", "--is-ancestor", head_sha, result["base_sha"]])
            if ancestry.returncode not in {0, 1}:
                ancestry.check_returncode()
            if ancestry.returncode == 0 or timestamp < cutoff:
                result["candidates"].append(
                    {
                        "branch": name,
                        "head_sha": head_sha,
                        "base_sha": result["base_sha"],
                        "merged_in_local_base": ancestry.returncode == 0,
                        "older_than_keep_window": timestamp < cutoff,
                        "status": "BLOCKED",
                        "reason": "authoritative_pr_lifecycle_evidence_required",
                    }
                )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {
            **result,
            "ok": False,
            "status": "BLOCKED",
            "reason": "git_observation_failed",
            "error_type": type(exc).__name__,
        }
    if result["candidates"]:
        result.update(
            ok=False, status="BLOCKED", reason="authoritative_pr_lifecycle_evidence_required"
        )
    logger.info(
        "branch_janitor: status=%s candidates=%d read_only=True",
        result["status"],
        len(result["candidates"]),
    )
    return result
