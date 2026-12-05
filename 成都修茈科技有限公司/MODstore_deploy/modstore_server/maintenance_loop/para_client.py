"""Para task state, device recovery and merge request transport."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from modstore_server.operational_errors import RECOVERABLE_ERRORS

from . import config, para_auth


def _fetch_para_task_report_excerpt(
    task_id: Optional[str],
    subtask_id: Optional[str],
    limit: int = 8000,
) -> str:
    if not task_id:
        return ""
    api_base = os.environ.get("MODSTORE_PARA_API_BASE", "").strip()
    if not api_base:
        return ""
    try:
        headers = para_auth._guest_auth_headers(api_base)
        with httpx.Client(
            timeout=20.0, trust_env=False, verify=para_auth._para_tls_verify()
        ) as client:
            resp = client.get(f"{api_base.rstrip('/')}/api/tasks/{task_id}", headers=headers)
            resp.raise_for_status()
            task = (resp.json() or {}).get("task") or {}
    except RECOVERABLE_ERRORS:
        config.logger.warning("failed to fetch Para task report logs")
        return ""
    chunks: List[str] = []
    for subtask in task.get("subTasks") or task.get("subtasks") or []:
        if subtask_id and str(subtask.get("id")) != str(subtask_id):
            continue
        for log in subtask.get("logs") or []:
            content = str(log.get("content") or "").strip()
            if content:
                chunks.append(content)
    return "\n".join(chunks)[-limit:]


def _fetch_para_task_state(api_base: str, task_id: str) -> Dict[str, Any]:
    headers = para_auth._guest_auth_headers(api_base)
    with httpx.Client(timeout=20.0, trust_env=False, verify=para_auth._para_tls_verify()) as client:
        resp = client.get(f"{api_base.rstrip('/')}/api/tasks/{task_id}", headers=headers)
        resp.raise_for_status()
        task = (resp.json() or {}).get("task") or {}
    return task if isinstance(task, dict) else {}


def _mark_para_task_merged(*, api_base: str, task_id: str, merge_sha: str) -> Dict[str, Any]:
    headers = para_auth._guest_auth_headers(api_base)
    with httpx.Client(timeout=30.0, trust_env=False, verify=para_auth._para_tls_verify()) as client:
        resp = client.post(
            f"{api_base.rstrip('/')}/api/tasks/{task_id}/merge",
            headers=headers,
            json={"merge_commit_sha": merge_sha},
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            raise ValueError("Para merge response must be a JSON object")
        return payload


def _request_para_task_merge(*, api_base: str, task_id: str) -> Dict[str, Any]:
    """Queue the already-pushed Para workspace only after loop gates pass.

    The CVM cannot reach GitHub directly, while the Para worker on the Mac can.
    Keeping this request here makes review, QA and ``autonomy_guard`` the sole
    authorization path; the device agent only prepares and pushes the branch.
    """
    workspace_root = (
        os.environ.get("MODSTORE_PARA_WORKSPACE_ROOT")
        or "/Users/a4243342/XCMAX-runtime/para-main-agent/workspace"
    ).strip()
    workspace_path = str(Path(workspace_root).expanduser() / task_id)
    headers = para_auth._guest_auth_headers(api_base)
    with httpx.Client(timeout=30.0, trust_env=False, verify=para_auth._para_tls_verify()) as client:
        resp = client.post(
            f"{api_base.rstrip('/')}/api/tasks/{task_id}/request-merge",
            headers=headers,
            json={"workspace_path": workspace_path, "auto_merge": True},
        )
        resp.raise_for_status()
        payload = resp.json()
    return {
        "ok": True,
        "para_response": payload,
        "reason": "merge_requested_after_loop_risk_gate",
        "workspace_path": workspace_path,
    }
