"""Pure completion decisions from durable business and model-usage receipts."""

from __future__ import annotations

import copy
import re
from typing import Any, Literal

from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_answers,
    goal_report_coverage,
)
from app.domain.task_lifecycle.results import (
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
)

ClassifiedRunStatus = Literal["blocked", "waiting_user", "running", "failed", "completed"]
WAITING_STATES = frozenset({"waiting_user", "waiting_approval", "pending_approval", "waiting_auth"})
ACTIVE_STATES = frozenset({"queued", "planning", "running", "retrying", "submitted", "accepted"})


def base_runtime_result(run_id: str) -> dict[str, Any]:
    return {
        "handler": "agent",
        "runtime": "xiaox",
        "run_id": run_id,
        "ok": False,
        "business_completed": False,
        "verified_operations": False,
        "runtime_completed": False,
        "output": "",
        "rounds": 0,
        "tool_calls": [],
        "trajectory": [],
        "session_messages": [],
        "run_events": [],
        "retryable": False,
        "legacy_fallback_allowed": False,
    }


def withhold_runtime_output(result: dict[str, Any], *, status: str, error: str) -> None:
    """Keep reviewed evidence, but retract an apparent success rejected by the host."""
    if isinstance(result.get("state_dimensions"), dict):
        result["state_dimensions"]["delivery_status"] = "withheld"
    result.pop("file_sources", None)
    if files := result.pop("output_artifacts", None):
        result["artifacts"] = [item for item in result.get("artifacts", []) if item not in files]
    result.update(
        ok=False,
        business_completed=False,
        reply_completed=False,
        exit_status=status,
        execution_state=status,
        error=error,
        output="本轮结果未通过核验，未发布正文。",
        session_messages=[
            message for message in result.get("session_messages", []) if message["role"] == "user"
        ],
    )


def runtime_failure_diagnostics(run: Any, result: dict[str, Any]) -> dict[str, str]:
    """Describe the current failure; recovered attempts remain in their own ledger."""
    stage = kind = reason = ""
    if result.get("exit_status") in {"goal_verification_required", "goal_verification_invalid_gap"}:
        report = run.metadata.get("runtime_goal_verification") or {}
        stage = "goal_verification"
        kind = str(
            result["exit_status"]
            if result["exit_status"] == "goal_verification_invalid_gap"
            else report.get("error_code") or "goal_verification_required"
        )
        reason = str(report.get("feedback") or result.get("error") or "")
    elif result.get("execution_state") == "unknown":
        model_unknown = model_unsettled(run.metadata.get("xiaox_runtime") or {})
        stage = "model" if model_unknown else "business"
        kind = "model_usage_unknown" if model_unknown else "business_outcome_unknown"
        reason = str(result.get("error") or "")
    elif not result.get("ok") and result.get("execution_state") in {"failed", "blocked"}:
        stage = str(run.metadata.get("runtime_failure_stage") or "runtime")
        kind = str(
            run.metadata.get("runtime_failure_kind")
            or result.get("error_code")
            or result.get("exit_status")
            or "runtime_failed"
        )
        reason = str(run.metadata.get("runtime_failure_reason") or result.get("error") or "")
        if kind == "model_call_budget_exhausted":
            stage = "model"
        elif kind in {"tool_call_budget_exhausted", "tool_loop_detected"}:
            stage = "planning"
    return {"failure_stage": stage, "failure_kind": kind, "failure_reason": reason}


def receipt_state(row: dict[str, Any]) -> str:
    """Require the durable child state and its latest receipt to agree.

    A late success from a timed-out, cancelled or replaced attempt cannot
    overwrite the original unknown effect or license a second dispatch.
    """
    receipt = row.get("receipt")
    if not isinstance(receipt, dict) or not receipt:
        return "unknown"
    state = str(row.get("state") or "").strip()
    reported = str(receipt.get("status") or "").strip()
    if (
        not state
        or not reported
        or state != reported
        or state in {"claimed", "unknown", "interrupted", "partial", "timed_out"}
        or execution_result_outcome_unknown(receipt, include_execution=True)
    ):
        return "unknown"
    return state


def receipt_verified(row: dict[str, Any]) -> bool:
    """Only host-backed, settled receipts can be presented as verified operations."""
    receipt = row.get("receipt")
    if not isinstance(receipt, dict):
        return False
    try:
        fingerprint = canonical_digest(
            {key: row.get(key) for key in ("tool_id", "action", "params")}
        )
    except (TypeError, ValueError):
        return False
    return (
        row.get("state") == "completed"
        and bool(row.get("child_run_id"))
        and bool(row.get("child_task_id"))
        and row.get("fingerprint") == fingerprint
        and receipt.get("run_id") == row["child_run_id"]
        and receipt.get("task_id") == row["child_task_id"]
        and receipt_state(row) == "completed"
        and receipt.get("success") is True
        and receipt.get("verified") is True
        and not execution_result_error(receipt)
    )


def released_runtime_artifacts(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Project only downloadable files proven by the original child readback."""
    if result.get("ok") is not True or result.get("execution_state") != "completed":
        return []
    return verified_receipt_artifacts(result.get("business_receipts") or [])


def verified_receipt_artifacts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract individually proven artifacts without deciding the parent outcome."""
    files: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not receipt_verified(row):
            continue
        receipt, run_id = row["receipt"], row["child_run_id"]
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", run_id):
            continue
        verification = receipt.get("verification") or {}
        if not isinstance(verification, dict) or verification.get("accepted") is not True:
            continue
        checked = {
            (evidence.get("artifact_id"), evidence.get("sha256"))
            for step in verification.get("steps") or []
            if isinstance(step, dict)
            for check in step.get("checks") or []
            if isinstance(check, dict)
            and check.get("source") == "run_artifact"
            and check.get("status") == "passed"
            and isinstance(evidence := check.get("evidence"), dict)
            and evidence.get("run_id") == run_id
            and isinstance(evidence.get("artifact_id"), str)
            and isinstance(evidence.get("sha256"), str)
        }
        for artifact in receipt.get("artifacts") or []:
            if not isinstance(artifact, dict) or artifact.get("artifact_type") not in {
                "file",
                "office_document",
            }:
                continue
            artifact_id, name = artifact.get("artifact_id"), artifact.get("name")
            metadata = artifact.get("metadata") or {}
            digest = metadata.get("sha256") if isinstance(metadata, dict) else None
            if (
                not isinstance(artifact_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", artifact_id)
                or not isinstance(name, str)
                or not name.strip()
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or (artifact_id, digest) not in checked
            ):
                continue
            uri = f"/api/agent/runs/{run_id}/artifacts/{artifact_id}"
            if artifact.get("uri") != uri:
                continue
            files[(run_id, artifact_id)] = {
                "run_id": run_id,
                "artifact_id": artifact_id,
                "name": name,
                "uri": uri,
                "artifact_type": artifact["artifact_type"],
                "metadata": {"sha256": digest},
            }
    return list(files.values())


def receipt_settled_failure(row: dict[str, Any]) -> bool:
    """A failed child may release its parent only with a settled original effect."""
    receipt = row.get("receipt") or {}
    return (
        receipt_state(row) in {"failed", "not_started", "not_executed"}
        and receipt.get("success") is False
        and (row.get("read_only") is True or execution_result_proven_not_executed(receipt))
    )


def model_unsettled(metadata: dict[str, Any]) -> bool:
    return bool(metadata.get("model_reconciliation_required")) or any(
        isinstance(request, dict) and request.get("state") in {"reserved", "unknown"}
        for request in (metadata.get("model_requests") or {}).values()
    )


def classification_metadata(run: Any) -> dict[str, Any]:
    return {
        **copy.deepcopy(run.metadata["xiaox_runtime"]),
        "goal_contract": run.metadata.get("runtime_goal_contract"),
        "goal_verification": run.metadata.get("runtime_goal_verification"),
        "goal_answers": goal_answers(run),
        **(
            {"runtime_hierarchy": copy.deepcopy(run.metadata["runtime_hierarchy"])}
            if "runtime_hierarchy" in run.metadata
            else {}
        ),
    }


def hierarchy_review_state(metadata: dict[str, Any], rows: list[dict[str, Any]]) -> dict | None:
    """Derive optional tree proof from the same original call receipts, never model status."""
    if "runtime_hierarchy" not in metadata:
        return None
    from app.domain.task_lifecycle.hierarchy import hierarchy_snapshot

    try:
        return hierarchy_snapshot(
            metadata["runtime_hierarchy"], {str(row.get("call_id") or ""): row for row in rows}
        )
    except (KeyError, TypeError, ValueError):
        return {
            "hierarchy_digest": canonical_digest(metadata["runtime_hierarchy"]),
            "all_business_verified": False,
            "error_code": "hierarchy_invalid",
        }


def hierarchy_report_verified(
    metadata: dict[str, Any], rows: list[dict[str, Any]], report: dict[str, Any] | None
) -> bool:
    hierarchy = hierarchy_review_state(metadata, rows)
    return hierarchy is None or (
        hierarchy.get("all_business_verified") is True
        and (report or {}).get("hierarchy_digest") == hierarchy.get("hierarchy_digest")
    )


def failure_diagnostics(run: Any, result: dict[str, Any]) -> dict[str, str]:
    """Describe the current failure; recovered attempts remain in their own ledger."""
    stage = kind = reason = ""
    if result.get("exit_status") in {"goal_verification_required", "goal_verification_invalid_gap"}:
        report = run.metadata.get("runtime_goal_verification") or {}
        stage = "goal_verification"
        kind = str(
            result["exit_status"]
            if result["exit_status"] == "goal_verification_invalid_gap"
            else report.get("error_code") or "goal_verification_required"
        )
        reason = str(report.get("feedback") or result.get("error") or "")
    elif result.get("execution_state") == "unknown":
        model_unknown = any(
            model_unsettled(run.metadata.get(key) or {})
            for key in ("xiaox_runtime", "codex_runtime")
        )
        stage = "model" if model_unknown else "business"
        kind = "model_usage_unknown" if model_unknown else "business_outcome_unknown"
        reason = str(result.get("error") or "")
    elif not result.get("ok") and result.get("execution_state") in {"failed", "blocked"}:
        stage = str(run.metadata.get("runtime_failure_stage") or "runtime")
        kind = str(
            run.metadata.get("runtime_failure_kind")
            or result.get("error_code")
            or result.get("exit_status")
            or "runtime_failed"
        )
        reason = str(run.metadata.get("runtime_failure_reason") or result.get("error") or "")
    return {"failure_stage": stage, "failure_kind": kind, "failure_reason": reason}


def classify_runtime_result(
    result: dict[str, Any],
    rows: list[dict[str, Any]],
    metadata: dict[str, Any],
    completion_mode: str,
    runtime_status: str,
) -> ClassifiedRunStatus:
    """Return the parent state using durable receipts, not model wording."""
    result.update(
        ok=False, business_completed=False, verified_operations=False, reply_completed=False
    )
    result["business_receipts"] = copy.deepcopy(rows)
    result["tool_calls"] = [
        {
            "tool": f"{row.get('tool_id', '')}.{row.get('action', '')}",
            "action_id": row.get("call_id"),
            "args": row.get("params") or {},
            "run_id": row.get("child_run_id"),
            "task_id": row.get("child_task_id"),
            "success": receipt_state(row) == "completed"
            and (row.get("receipt") or {}).get("success") is True,
            "verified": receipt_verified(row),
            "execution_state": receipt_state(row),
        }
        for row in rows
    ]
    states = {receipt_state(row) for row in rows}
    # A successful write claim without host identity/verification may have
    # committed. Do not promote it to a confirmed effect or allow a replay.
    unbound_write = any(
        receipt_state(row) == "completed"
        and row.get("read_only") is not True
        and row["receipt"].get("success") is True
        and not receipt_verified(row)
        for row in rows
    )
    if "unknown" in states or unbound_write or model_unsettled(metadata):
        result.update(
            exit_status="unknown",
            execution_state="unknown",
            reconciliation_required=True,
            needs_verification=True,
            retryable=False,
            error="执行或模型计量结果尚未确定，请核对原任务回执",
            output="执行或模型计量结果尚未确定，请核对原任务回执。",
        )
        return "blocked"
    if states & WAITING_STATES:
        waiting = [row.get("receipt") or {} for row in rows if receipt_state(row) in WAITING_STATES]
        clarification = next(
            (
                receipt["clarification"]
                for receipt in waiting
                if receipt.get("needs_user_input") is True
                and isinstance(receipt.get("clarification"), dict)
            ),
            None,
        )
        result.update(
            exit_status="waiting_user",
            execution_state="waiting_user",
            pending_approval=any(
                receipt.get("pending_approval", not receipt.get("needs_user_input"))
                for receipt in waiting
            ),
            output="业务任务正在等待审批或授权，尚未完成。",
        )
        if clarification is not None:
            question = str(clarification.get("question") or "请补充原任务信息")
            result.update(
                needs_user_input=True,
                clarification=copy.deepcopy(clarification),
                clarification_question=question,
                output=question,
            )
        return "waiting_user"
    if states & ACTIVE_STATES:
        result.update(
            exit_status="running", execution_state="running", output="业务任务仍在执行，尚未完成。"
        )
        return "running"
    if metadata.get("waiting_input"):
        question = str((metadata.get("waiting_input") or {}).get("question") or "请补充任务信息")
        result.update(
            exit_status="waiting_user",
            execution_state="waiting_user",
            needs_user_input=True,
            clarification_question=question,
            output=question,
        )
        return "waiting_user"
    verified_rows = [row for row in rows if receipt_verified(row)]
    report = metadata.get("goal_verification")
    if not isinstance(report, dict):
        report = {}
    reviewed_output = str(result.get("goal_response", result.get("output")) or "")
    coverage = goal_report_coverage(
        metadata.get("goal_contract"),
        rows,
        reviewed_output,
        metadata.get("goal_answers"),
        report,
    )
    if not hierarchy_report_verified(metadata, rows, report):
        coverage = {**coverage, "completed": False}
    result["goal_coverage"] = coverage
    unavailable_plan = result.pop("plan_unavailable", "")
    # Historic failures only cease to block when their *own* receipt proves
    # no side effect and the full original goal is independently verified.
    # A failed write with an unknown effect remains non-replayable.
    terminal_failures = [
        row
        for row in rows
        if receipt_state(row) in {"cancelled", "rejected"}
        or (receipt_state(row) == "failed" and row.get("read_only") is not True)
    ]
    result["verified_operations"] = bool(verified_rows) and all(
        (row.get("receipt") or {}).get("success") is not True or row in verified_rows
        for row in rows
    )

    if (
        any(row.get("read_only") is not True for row in verified_rows)
        and terminal_failures
        and not (
            coverage["completed"]
            and all(
                receipt_state(row) == "failed"
                and execution_result_proven_not_executed(row.get("receipt") or {})
                for row in terminal_failures
            )
        )
    ):
        # No-effect receipts alone do not authorize recovery of an unverified goal.
        # Receipt projection separately fences continuation on newly settled children.
        result.update(
            exit_status="partial",
            execution_state="partial",
            reconciliation_required=True,
            retryable=False,
            runtime_status=runtime_status,
            runtime_completed=False,
            error="部分业务写入已确认，后续操作未完成，须核对原任务回执",
            output="部分业务写入已确认，后续操作未完成；请核对原任务回执，勿重复提交。",
        )
        return "blocked"
    mode = str(coverage["mode"])
    if runtime_status != "completed" and (
        not coverage["completed"] or mode == "reply" or runtime_status in {"cancelled", "paused"}
    ):
        result.update(
            exit_status=runtime_status or "failed",
            execution_state="failed",
            runtime_status=runtime_status,
            runtime_completed=False,
            error=result.get("error") or "本轮运行尚未完成，未确认任务完成",
            output="本轮运行尚未完成，未确认任务完成。",
        )
        return "failed"
    if not coverage["completed"]:
        feedback = str((report or {}).get("feedback") or "原始目标仍需逐项核对。")
        result.update(
            exit_status="goal_verification_required",
            execution_state="blocked",
            error="已执行动作不等于整体目标完成，原任务目标仍需核对",
            output=(
                unavailable_plan
                if unavailable_plan and report.get("error_code") == "plan_delivery_unavailable"
                else "本轮未通过完整性核验，原任务与回执已保留，请核对后重试。整体目标尚未核验完成。"
            ),
            goal_response=reviewed_output,
            verification_feedback=feedback,
            retryable=isinstance(report, dict)
            and report.get("status") in {"needs_work", "unavailable"},
        )
        return "blocked"
    if mode == "reply" and not reviewed_output.strip():
        result.update(
            exit_status="empty_reply",
            execution_state="failed",
            error="模型轮次没有返回可交付的回复",
            output="本轮未返回可交付的回复。",
            runtime_status=runtime_status,
            runtime_completed=True,
        )
        return "failed"
    result["goal_response"] = reviewed_output
    if mode == "business" and (runtime_status != "completed" or not reviewed_output.strip()):
        result.update(
            output=f"已按原任务回执逐项核验全部 {coverage['required']} 项目标，业务任务已完成。",
            runtime_error=result.pop("error", ""),
            runtime_error_code=result.pop("error_code", ""),
        )
    result.update(
        ok=True,
        exit_status="completed" if mode == "business" else "reply_completed",
        execution_state="completed",
        business_completed=mode == "business",
        reply_completed=mode == "reply",
        runtime_status=runtime_status,
        runtime_completed=runtime_status == "completed",
    )
    return "completed"


def hierarchy_incomplete_update(hierarchy: dict[str, Any]) -> dict[str, Any]:
    return {
        "error_code": hierarchy.get("error_code") or "hierarchy_incomplete",
        "feedback": "层级任务仍有未核验目标；请继续原任务分解或执行，不能报告整体完成。",
        "pending_goal_node_ids": [
            key
            for key, node in hierarchy.get("nodes", {}).items()
            if not node.get("child_node_ids") and node.get("state") != "verified"
        ],
    }


def hierarchy_review_payload(
    hierarchy: dict[str, Any], rows: list[dict[str, Any]]
) -> tuple[dict[str, Any], str]:
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    task_hierarchy = {
        **{
            key: hierarchy[key]
            for key in ("version", "hierarchy_digest", "root_node_id", "all_business_verified")
        },
        "dependency_digest": canonical_digest(hierarchy["execution_dependencies"]),
        "nodes": {
            key: {
                **{field: node[field] for field in ("parent_node_id", "kind", "state")},
                "evidence_ids": sorted(
                    {row["child_run_id"] for row in rows if row.get("goal_node_id") == key}
                ),
            }
            for key, node in hierarchy["nodes"].items()
        },
    }
    rule = (
        "任务树是执行者提交的目标组织方式，不定义验收范围。逐层对照独立业务回执核验，"
        "再独立检查全部原始请求与约束；已核验子节点不能替代原始目标完整性判断。"
    )
    return task_hierarchy, rule


def review_evidence_view(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Send outcome facts once; keep full receipts for host-side verification."""
    view = []
    for row in rows:
        receipt = row["receipt"]
        verification = receipt.get("verification") or {}
        calls = []
        for call in receipt.get("tool_calls") or []:
            item = {
                key: call.get(key) for key in ("tool_id", "action", "status", "output", "error")
            }
            if call.get("params") != row.get("params"):
                item["params"] = call.get("params")
            calls.append(item)
        view.append(
            {
                "evidence_id": row["evidence_id"],
                "tool_id": row["tool_id"],
                "action": row["action"],
                "params": row["params"],
                "read_only": row["read_only"],
                "state": row["state"],
                "receipt": {
                    key: receipt.get(key)
                    for key in (
                        "success",
                        "verified",
                        "status",
                        "message",
                        "pending_approval",
                        "needs_user_input",
                        "reconciliation_required",
                    )
                }
                | {
                    "verification": {
                        "status": verification.get("status"),
                        "accepted": verification.get("accepted"),
                        "steps": [
                            {key: step.get(key) for key in ("status", "accepted", "code", "checks")}
                            for step in verification.get("steps") or []
                        ],
                    },
                    "tool_calls": calls,
                    "artifacts": [
                        {
                            key: artifact.get(key)
                            for key in (
                                "artifact_id",
                                "artifact_type",
                                "name",
                                "uri",
                                "mime_type",
                            )
                        }
                        | {"sha256": (artifact.get("metadata") or {}).get("sha256")}
                        for artifact in receipt.get("artifacts") or []
                    ],
                },
            }
        )
    return view


