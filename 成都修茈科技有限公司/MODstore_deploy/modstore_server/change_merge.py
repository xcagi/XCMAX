"""Conflict detection preserves submitted worktree evidence; model output is a candidate."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict, List, Tuple

from modstore_server.employee_change_request_verification import (
    _guard_under_workspace,
    file_baseline,
    read_baseline_text,
    validate_file_baseline,
)
from modstore_server.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def change_data(row: Any) -> Tuple[dict, str, str, str]:
    """Parse a persisted proposal without coercing unknown data into writable text."""
    data = json.loads(row.diff_blob or "{}")
    if not isinstance(data, dict):
        raise ValueError("diff_blob must contain an object")
    if not isinstance(data.get("content"), str):
        raise ValueError("proposal content must be complete text")
    path, workspace = (
        data.get("path"),
        data.get("workspace_root") or row.workspace_root_hint,
    )
    if (
        not isinstance(path, str)
        or not path.strip()
        or not isinstance(workspace, str)
        or not workspace.strip()
    ):
        raise ValueError("missing path or workspace_root")
    target = _guard_under_workspace(workspace, path)
    if target is None:
        raise ValueError("path outside workspace or symlink")
    validate_file_baseline(data.get("file_baseline"), target)
    return data, workspace, path, target


def detect_conflict(change_request_id: int, target_path: str) -> Tuple[bool, List[int]]:
    """Unknown evidence is a conflict, including dirty files and missing originals."""
    from modstore_server.models import EmployeeChangeRequest, get_session_factory

    try:
        with get_session_factory()() as session:
            row = session.get(EmployeeChangeRequest, int(change_request_id))
            if row is None:
                return True, []
            data, workspace, path, target = change_data(row)
            if path != target_path:
                return True, []
            conflicting = []
            for other in session.query(EmployeeChangeRequest).filter(
                EmployeeChangeRequest.id != int(change_request_id),
                EmployeeChangeRequest.status.in_(["applying", "outcome_unknown"]),
            ):
                try:
                    _, _, _, other_target = change_data(other)
                    if other_target == target:
                        conflicting.append(int(other.id))
                except RECOVERABLE_ERRORS:
                    if other.workspace_root_hint == row.workspace_root_hint:
                        conflicting.append(int(other.id))
            return (
                bool(conflicting) or file_baseline(workspace, path) != data["file_baseline"],
                conflicting,
            )
    except RECOVERABLE_ERRORS:
        logger.exception("conflict evidence unavailable for CR %d", change_request_id)
        return True, []


def llm_merge_contents(original: str, content_a: str, content_b: str, path: str) -> str:
    """Produce a full, unapproved candidate. Failure never selects either version."""
    from modstore_server.runtime_async import run_coro_sync
    from modstore_server.services.llm import (
        chat_dispatch_via_platform_only,
        resolve_platform_bench_llm,
    )

    prompt = f"""你是代码合并助手。保留三个版本中的有效业务语义和测试，生成待人工复核的候选完整文件。

文件路径: {path}

=== 原始版本 ===
{original}

=== 版本 A ===
{content_a}

=== 版本 B ===
{content_b}

只输出完整候选文件内容，不加解释或 markdown 代码块；该候选不能自动落盘。"""

    async def propose() -> str:
        provider, model = resolve_platform_bench_llm()
        if not provider or not model:
            raise RuntimeError("platform LLM is not configured for merge review")
        response = await chat_dispatch_via_platform_only(
            provider,
            model,
            [{"role": "user", "content": prompt}],
        )
        if response.get("ok") is not True:
            raise RuntimeError(str(response.get("error") or "model merge failed"))
        content = response.get("content")
        if not isinstance(content, str):
            raise ValueError("model returned an invalid merge candidate")
        return content

    merged = run_coro_sync(propose())
    if not isinstance(merged, str) or not merged.strip():
        raise ValueError("model returned no reviewable merge candidate")
    return merged


def resolve_conflict(change_request_id: int, merge_strategy: str) -> Dict[str, Any]:
    """Return a refusal or a review candidate, never authorization to overwrite."""
    result: Dict[str, Any] = {
        "ok": False,
        "strategy": merge_strategy,
        "requires_review": True,
        "error": "conflict detected; preserve current work and submit a reviewed replacement",
    }
    if merge_strategy == "fail_on_conflict":
        return result
    if merge_strategy != "llm_merge":
        result["error"] = "unsupported merge strategy; automatic overwrite is forbidden"
        return result
    try:
        from modstore_server.models import EmployeeChangeRequest, get_session_factory

        with get_session_factory()() as session:
            row = session.get(EmployeeChangeRequest, int(change_request_id))
            if row is None:
                raise ValueError("CR not found")
            data, workspace, path, _ = change_data(row)
        baseline = data["file_baseline"]
        original = data.get("original_content")
        if not isinstance(original, str):
            raise ValueError("original contents unavailable; cannot generate a three-way candidate")
        if baseline["exists"]:
            if hashlib.sha256(original.encode("utf-8")).hexdigest() != baseline["sha256"]:
                raise ValueError("original contents do not match the submitted baseline")
        elif original:
            raise ValueError("absent original must have empty content")
        current = file_baseline(workspace, path)
        current_content = read_baseline_text(workspace, path, current)
        result["merged_content"] = llm_merge_contents(
            original, current_content, data["content"], path
        )
        result["candidate_baseline"] = current
    except RECOVERABLE_ERRORS as exc:
        result["error"] = str(exc)
    return result


__all__ = ["detect_conflict", "resolve_conflict", "llm_merge_contents"]
