"""Read original scoped business receipts; never dispatch or replay an action."""

from __future__ import annotations

import copy
import hashlib
import re
import time
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from app.application.agent_orchestrator import run_lifecycle
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    active_plan_steps,
    tool_call_from_dict,
)
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.application.agent_orchestrator.tool_permission import redact
from app.domain.task_lifecycle.agent_runtime_results import (
    ACTIVE_STATES,
    WAITING_STATES,
    model_unsettled,
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
)
from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
    execution_result_states,
    verification_supports_business_completion,
    verification_supports_owned_screen_completion,
    verification_supports_surface_completion,
)
from app.infrastructure.xiaox.binding import (
    XiaoxBinding,
    XiaoxBindingError,
    XiaoxBindingStore,
    canonical_digest,
)


def project_child_calls(run: AgentRun, rows: list[dict[str, Any]]) -> None:
    """Display child receipts while retaining their original verification owner."""
    known = {call.call_id for call in run.tool_calls}
    # Historical display records stay immutable; only exact child provenance maps a rename.
    legacy = {
        (call.call_id, call.metadata.get("child_run_id"), call.metadata.get("child_call_id"))
        for call in run.tool_calls
        if (call.metadata or {}).get("source") == "codex_child_receipt"
    }
    for row in rows:
        child_id = str(row.get("child_run_id") or "")
        receipt = row.get("receipt")
        if not child_id or not isinstance(receipt, dict):
            continue
        for raw in receipt.get("tool_calls") or []:
            if not isinstance(raw, dict) or not raw.get("call_id"):
                continue
            suffix = hashlib.sha256(f"{child_id}:{raw['call_id']}".encode()).hexdigest()[:40]
            projection_id = "xiaox_" + suffix
            if projection_id in known or ("codex_" + suffix, child_id, raw["call_id"]) in legacy:
                continue
            payload = copy.deepcopy(raw)
            payload["call_id"] = projection_id
            child_metadata = payload.get("metadata") or {}
            payload["metadata"] = {
                **{
                    key: value
                    for key, value in child_metadata.items()
                    if not key.startswith("verification")
                },
                "source": "xiaox_child_receipt",
                "child_run_id": child_id,
                "child_call_id": raw["call_id"],
                # Redacted display payload is not the child's output or verification record.
                "child_verification": {
                    "contract_sha256": (child_metadata.get("verification_contract") or {}).get(
                        "contract_sha256"
                    ),
                    "output_sha256": child_metadata.get("verification_output_sha256"),
                    "report_sha256": (child_metadata.get("verification") or {}).get(
                        "report_sha256"
                    ),
                },
            }
            run.tool_calls.append(tool_call_from_dict(payload))
            known.add(projection_id)


def resume_error(
    store: XiaoxBindingStore, binding: XiaoxBinding, rows: list[dict[str, Any]]
) -> str:
    if error := run_lifecycle.continuation_conversation_error(binding.run, binding.context):
        return error
    original_metadata = binding.metadata
    if model_unsettled(original_metadata):
        return "原模型请求或计量结果尚待核对，禁止自动恢复"
    for row in rows:
        if receipt_state(row) == "unknown":
            return "业务结果尚未确定，禁止恢复模型执行或重放工具"
        child_id = str(row.get("child_run_id") or "")
        child = store.repository.get(child_id) if child_id else None
        if child is not None and child.status in {"failed", "blocked"}:
            original = original_metadata.get("calls", {}).get(str(row.get("call_id")))
            no_effect = failed_execution_receipt(child)
            if (
                no_effect is not None
                and not run_lifecycle.requires_retry_reconciliation(child)
                and receipt_state(row) == "failed"
                and row["receipt"].get("execution") == no_effect
                and isinstance(original, dict)
                and all(
                    original.get(key) == row.get(key)
                    for key in ("fingerprint", "tool_id", "action", "params", "child_task_id")
                )
                and read_call_receipt(store, binding, original) == row["receipt"]
            ):
                # Original rejection proves no write; continue without replaying this child.
                continue
            # Never retry a child here; still enforce the continuation guard first.
            if error := run_lifecycle.safe_continuation_error(child):
                return error
    return ""


def _safe_output(value: Any) -> Any:
    if isinstance(value, dict):
        return redact({k: _safe_output(v) for k, v in value.items() if not str(k).startswith("_")})
    if isinstance(value, list):
        return [_safe_output(v) for v in value]
    return value


def _unknown(call: dict[str, Any]) -> dict[str, Any]:
    return {
        "success": False,
        "verified": False,
        "status": "unknown",
        "outcome": "unknown",
        "task_id": call["child_task_id"],
        "run_id": call.get("child_run_id", ""),
        "reconciliation_required": True,
        "retryable": False,
        "message": "原业务调用结果尚未确定；请核对原任务，不可重新提交相同操作",
    }


def _verified_step(run: AgentRun, step: Any, record: Any) -> bool:
    """A successful step needs its independently persisted matching tool call."""
    from app.application.agent_orchestrator.result_verification import verified_step_output

    if step is None or record is None:
        return False
    output = verified_step_output(run, step)
    return bool(
        step.status == record.status == "completed"
        and (record.node_id, record.tool_id, record.action, record.params, record.output)
        == (step.node_id, step.tool_id, step.action, step.params, step.output)
        and output.get("success") is True
        and not execution_result_error(output)
        and not execution_result_outcome_unknown(step.output, include_execution=True)
        and not any(
            isinstance(row.get("status_code"), int) and row["status_code"] >= 400
            for row in execution_result_envelopes(step.output)
        )
    )


def _pending_step(run: AgentRun, step: Any, record: Any) -> bool:
    """An acknowledged effect can wait while its host is parked for readback."""
    from app.application.agent_orchestrator.result_verification import (
        _binding_valid,
        pending_execution_receipt,
    )

    if (
        run.status != "blocked"
        or step is None
        or record is None
        or step.status != "completed"
        or record.status != "completed"
        or not pending_execution_receipt(record.output)
        or (record.metadata.get("verification") or {}).get("status")
        not in {"pending", "inconclusive", "verified"}
        or (
            (run.metadata.get("recovery") or {}).get("state") != "result_pending"
            and not _verified_step(run, step, record)
        )
        or any(
            isinstance(row.get("status_code"), int) and row["status_code"] >= 400
            for row in execution_result_envelopes(record.output)
        )
    ):
        return False
    try:
        return _binding_valid(
            run,
            step,
            record,
            run.metadata.get("runtime_context") or {},
            record.metadata.get("verification_contract"),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _failed_execution_receipt(child: Any, step: Any, record: Any) -> dict[str, Any] | None:
    """Project only the bound, frozen original rejection; never infer from failure."""
    from app.application.agent_orchestrator.result_verification import _binding_valid

    if (
        record is None
        or child.status != "failed"
        # Later attempts are not this frozen receipt; a new rejection cannot hide earlier effects.
        or len(child.tool_calls) != 1
        or bool(child.artifacts)
        or step.status != "failed"
        or record.status != "failed"
        or not execution_result_proven_not_executed(record.output)
    ):
        return None
    try:
        if not _binding_valid(
            child,
            step,
            record,
            child.metadata.get("runtime_context") or {},
            record.metadata.get("verification_contract"),
        ):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    execution = record.output["execution"]
    return {key: execution[key] for key in ("outcome", "committed", "effect") if key in execution}


def _settled_call(child: AgentRun, step: Any, record: Any) -> str:
    """Check every original attempt, including superseded writes, against its binding."""
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        _binding_valid,
    )

    if step is None or record.status not in {"completed", "failed"}:
        return ""
    if execution_result_outcome_unknown(record.output, include_execution=True):
        return ""
    contract = record.metadata.get("verification_contract")
    original = replace(
        step, params=copy.deepcopy(record.params), output=copy.deepcopy(record.output)
    )
    try:
        if not _binding_valid(
            child, original, record, child.metadata.get("runtime_context") or {}, contract
        ):
            return ""
        if contract.get("read_only") is True:
            return "read"
        if record.status == "failed" and execution_result_proven_not_executed(record.output):
            return "not_executed"
        if (
            record.status == "completed"
            and (record.metadata.get("verification") or {}).get("status") == "verified"
            and _accepted_report_valid(child, original, record)
        ):
            return "verified_effect"
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return ""


def _legacy_http_rejection(child: AgentRun, step: Any, record: Any) -> bool:
    """Keep an old explicit denial visible as failed, without minting no-effect proof."""
    return bool(
        child.status == "completed"
        and not child.metadata.get("plan_revision")
        and len(child.steps) == len(child.tool_calls) == 1
        and not child.artifacts
        and not record.metadata.get("verification_contract")
        and step is not None
        and step.status == record.status == "completed"
        and (record.node_id, record.tool_id, record.action, record.params, record.output)
        == (step.node_id, step.tool_id, step.action, step.params, step.output)
        and isinstance(record.output, dict)
        and record.output.get("success") is False
        and type(record.output.get("status_code")) is int
        and record.output.get("status_code") in {401, 403}
        and all(
            not execution_result_states(row) - {"failed", "rejected", "not_started", "not_executed"}
            and "execution" not in row
            and row.get("effect") in (None, "none")
            and not any(
                row.get(key)
                for key in (
                    "success",
                    "ok",
                    "verified",
                    "accepted",
                    "execution_accepted",
                    "committed",
                    "pending_approval",
                    "requires_token",
                    "needs_user_input",
                    "requires_user_decision",
                    "in_flight",
                    "unknown",
                )
            )
            for row in execution_result_envelopes(record.output, include_execution=True)
        )
    )


def failed_execution_receipt(child: AgentRun) -> dict[str, Any] | None:
    """A revised failure is effect-free only when every original write proves it."""
    if len(child.steps) == len(child.tool_calls) == 1:
        return _failed_execution_receipt(child, child.steps[0], child.tool_calls[0])
    from app.application.agent_orchestrator.compensation import registered_compensation_steps

    if (
        not (
            (child.metadata.get("plan_revision") or {}).get("version")
            or registered_compensation_steps(child)
        )
        or child.status != "failed"
        or run_lifecycle.requires_retry_reconciliation(child)
        or not child.tool_calls
    ):
        return None
    steps = {step.step_id: step for step in child.steps}
    calls = {record.call_id: record for record in child.tool_calls}
    if len(steps) != len(child.steps) or len(calls) != len(child.tool_calls):
        return None
    attempted = {record.step_id for record in calls.values()}
    if any(
        step.status in {"running", "retrying"}
        or (step.step_id not in attempted and (step.attempt_count or step.started_at))
        for step in child.steps
    ):
        return None
    settled = {
        key: _settled_call(child, steps.get(record.step_id), record)
        for key, record in calls.items()
    }
    if not any(
        execution_result_proven_not_executed(record.output) for record in calls.values()
    ) or any(state not in {"read", "not_executed"} for state in settled.values()):
        return None
    # A reader may publish checked files; unbound artifacts cannot claim that nothing was written.
    from app.application.agent_orchestrator.result_verification import _accepted_report_valid

    for artifact in child.artifacts:
        artifact_call_id = (artifact.metadata or {}).get("call_id")
        record = calls.get(artifact_call_id) if isinstance(artifact_call_id, str) else None
        if (
            record is None
            or settled[record.call_id] != "read"
            or not _accepted_report_valid(child, steps[record.step_id], record)
        ):
            return None
    return {"outcome": "not_executed", "committed": False, "effect": "none"}


def _failed_step_detail(child: Any) -> str:
    """Return the concrete tool error so the next turn can repair the plan."""
    for step in getattr(child, "steps", None) or []:
        output = getattr(step, "output", None)
        if not isinstance(output, dict):
            continue
        payload = output.get("data")
        if not isinstance(payload, dict):
            continue
        result = payload.get("result")
        if not isinstance(result, dict):
            continue
        for row in result.get("outputs") or []:
            if not isinstance(row, dict):
                continue
            inner = row.get("output")
            detail = inner.get("error") if isinstance(inner, dict) else None
            if detail:
                return str(detail)
    return ""


def read_call_receipt(
    store: XiaoxBindingStore, binding: XiaoxBinding, call: dict[str, Any]
) -> dict[str, Any]:
    """Read business truth, never turn completion or MCP transport success."""
    metadata = binding.run.metadata["xiaox_runtime"]
    store._validate_goal(binding.run, metadata)
    if (call.get("tool_id"), call.get("action")) == ("xcmax_workflow", "execute"):
        return {**_unknown(call), "error_code": "retired_runtime_contract"}
    child_run_id = str(call.get("child_run_id") or "")
    child = store.repository.get(child_run_id) if child_run_id else None
    if child is None and not child_run_id:
        task = store.repository.get_task(
            user_id=binding.run.user_id,
            task_id=call["child_task_id"],
            tenant_id=tenant_id_of_run(binding.run),
        )
        if task is not None:
            # A lost ACK may adopt only the original admission, not a later attempt's proof.
            if task.attempt != 1 or task.run_count != 1:
                return _unknown(call)
            child = store.repository.get(task.active_run_id)
    if child is None:
        if (
            not child_run_id
            and call.get("state") == "claimed"
            and call.get("generation") == metadata.get("generation")
            and metadata.get("coordinator_active")
            and not metadata.get("revoked")
            and float(metadata.get("expires_at", 0)) > time.time()
        ):
            return {
                "success": False,
                "verified": False,
                "status": "claimed",
                "task_id": call["child_task_id"],
                "run_id": "",
                "in_progress": True,
                "retryable": False,
                "message": "原调用正在登记业务任务，请读取原调用状态",
            }
        return _unknown(call)
    context = child.metadata.get("runtime_context") or {}
    if (
        child.user_id != binding.run.user_id
        or tenant_id_of_run(child) != tenant_id_of_run(binding.run)
        or mod_id_of_run(child) != mod_id_of_run(binding.run)
        or context.get("parent_run_id") != binding.run_id
        or (child.metadata.get("task_context") or {}).get("task_id") != call["child_task_id"]
    ):
        raise XiaoxBindingError("owner_changed", "业务回执不属于当前运行范围")
    if child.metadata.get("subtask_contract"):
        from app.application.agent_orchestrator.subtask_contracts import validate_subtask_binding

        try:
            validate_subtask_binding(child, binding.run, current_goal=False)
        except ValueError as exc:
            raise XiaoxBindingError("evidence_mismatch", "原子任务合同与回执不一致") from exc
    outputs = [step.output for step in child.steps] + [record.output for record in child.tool_calls]
    total_cost = max(
        int(child.metadata.get("ai_cost_units_total") or 0),
        sum(int(record.cost_units or 0) for record in child.tool_calls)
        + sum(int(record.cost_units or 0) for record in child.llm_calls),
    )
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.application.agent_orchestrator.trace_payloads import project_call_receipts

    verification = summarize_verification(child)
    execution = failed_execution_receipt(child)
    steps = {step.step_id: step for step in child.steps}
    pending_calls = {
        record.call_id
        for record in child.tool_calls
        if _pending_step(child, steps.get(record.step_id), record)
    }
    # The executor commits the raw receipt before QC; the active child still owns verification.
    unverified_effect = child.status not in ACTIVE_STATES and any(
        (record.metadata.get("verification_contract") or {}).get("read_only") is not True
        and record.call_id not in pending_calls
        and not _settled_call(child, steps.get(record.step_id), record)
        and not _legacy_http_rejection(child, steps.get(record.step_id), record)
        for record in child.tool_calls
    )
    unknown = (
        bool(child.metadata.get("non_retryable"))
        and (child.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
    )
    nodes = (child.metadata.get("plan") or {}).get("nodes") or []
    from app.application.agent_orchestrator.compensation import registered_compensation_steps

    compensations = registered_compensation_steps(child)
    planned_steps = active_plan_steps(child)
    revision = child.metadata.get("plan_revision") or {}
    if revision.get("version", 0):
        from app.infrastructure.xiaox.plan_revisions import revised_receipt_matches

        if not revised_receipt_matches(child, call):
            raise XiaoxBindingError("evidence_mismatch", "修订图不能绑定原调用和当前步骤")
    else:
        if len(nodes) != 1 or len(planned_steps) != 1:
            raise XiaoxBindingError("evidence_mismatch", "业务任务已偏离原调用动作")
        node, step = nodes[0], planned_steps[0]
        if (
            canonical_digest({key: node.get(key) for key in ("tool_id", "action", "params")})
            != call["fingerprint"]
            or node.get("node_id") != step.node_id
            or node.get("tool_id") != step.tool_id
            or node.get("action") != step.action
            or node.get("params") != step.params
            or list(node.get("depends_on") or []) != step.depends_on
        ):
            raise XiaoxBindingError("evidence_mismatch", "业务任务已偏离原调用动作")
    if (
        unknown
        or unverified_effect
        or any(
            execution_result_outcome_unknown(output, include_execution=True) for output in outputs
        )
    ):
        return {
            **_unknown(call),
            "run_id": child.run_id,
            "child_updated_at": child.updated_at,
            "ai_cost_units_total": total_cost,
            "verification": _safe_output(verification),
            "tool_calls": [_safe_output(record.to_dict()) for record in child.tool_calls],
            "call_receipts": project_call_receipts(child),
        }
    latest = {record.step_id: record for record in child.tool_calls}
    completed_steps = [
        step
        for step in active_plan_steps(child, include_compensations=True)
        if step.status != "skipped"
    ]
    from app.application.agent_orchestrator.result_verification import verified_effect_receipt

    verified = (
        child.status == "completed"
        and bool(completed_steps)
        and verification["accepted"]
        and all(_verified_step(child, step, latest.get(step.step_id)) for step in completed_steps)
        and all(verified_effect_receipt(child, step) for step in compensations)
        and not child.metadata.get("compensation_pending_node_ids")
        and not {step.node_id for step in planned_steps}.intersection(
            child.metadata.get("compensated_node_ids") or []
        )
    )
    if verified and child.metadata.get("subtask_contract"):
        from app.application.agent_orchestrator.run_audit_scope import _independently_verified_child
        from app.application.agent_orchestrator.subtask_contracts import (
            validate_run_contract_output,
        )

        readback_failure: dict[str, Any] = {}
        try:
            validate_run_contract_output(child)
            if isinstance(child.metadata.get("xiaox_runtime"), dict) or not any(
                step.action.startswith("browser_") for step in completed_steps
            ):
                verified = _independently_verified_child(
                    copy.deepcopy(child),
                    store.repository.get,
                    contracted=True,
                    require_business_completion=False,
                    readback_failure=readback_failure,
                )
        except ValueError:
            verified = False
        if not verified and readback_failure.get("code") in {
            "result_read_permission_unavailable",
            "verification_credential_denied",
        }:
            # Losing observe permission cannot relabel the original effect; fail before snapshot.
            raise XiaoxBindingError(
                str(readback_failure["code"]),
                "当前授权不足，无法重新核验；原业务执行回执保持不变",
            )
    from app.application.agent_orchestrator.run_audit_scope import collect_result_manifest

    status = child.status
    if status == "blocked" and any(record.call_id in pending_calls for record in latest.values()):
        status = "running"
    result_manifest = collect_result_manifest(child, store.repository.get)
    reconciliation_required = status == "completed" and result_manifest["state"] == "unknown"
    if reconciliation_required:
        status = "unknown"
    elif status == "completed" and not verified:
        status = "failed"
    control_only = (
        verified
        and verification.get("status") == "not_required"
        and any(
            (record.metadata.get("verification_contract") or {}).get("result_semantics")
            == "control"
            for record in latest.values()
        )
    )
    business_verified = (
        verified and not control_only and verification_supports_business_completion(verification)
    )
    from app.domain.autonomy.browser_policy import BROWSER_OBSERVATIONS

    def _step_surface_verified(step: Any, record: Any) -> bool:
        if record is None:
            return False
        if step.action in BROWSER_OBSERVATIONS:
            report = record.metadata.get("verification")
            checks = report.get("checks") if isinstance(report, dict) else None
            check = checks[0] if isinstance(checks, list) and len(checks) == 1 else None
            evidence = check.get("evidence") if isinstance(check, dict) else None
            session_id = (
                record.output.get("session_id") if isinstance(record.output, dict) else None
            )
            return bool(
                isinstance(report, dict)
                and report.get("protocol") == "xcagi.result-verification.v1"
                and report.get("status") == "verified"
                and report.get("accepted") is True
                and report.get("code") == "result_verified"
                and isinstance(check, dict)
                and check.get("check_id") == "browser_session"
                and check.get("source") == "browser_session"
                and check.get("status") == "passed"
                and isinstance(evidence, dict)
                and evidence.get("verification_scope") == "visible_page_observation"
                and evidence.get("current_state_verified") is True
                and evidence.get("business_effect_verified") is False
                and isinstance(session_id, str)
                and bool(session_id)
                and evidence.get("session_id") == session_id
            )
        report = record.metadata.get("verification")
        contract = record.metadata.get("verification_contract")
        return verification_supports_owned_screen_completion(
            report, contract, record.output
        ) or verification_supports_surface_completion(report, contract, record.output)

    surface_verified = bool(
        verified
        and child.metadata.get("subtask_contract")
        and not business_verified
        and all(_step_surface_verified(step, latest.get(step.step_id)) for step in completed_steps)
    )
    from app.application.agent_orchestrator.result_verification import (
        verification_supports_preview_observation,
    )

    def _step_preview_verified(step: Any, record: Any) -> bool:
        if record is None:
            return False
        return verification_supports_preview_observation(
            record.metadata.get("verification"),
            record.output,
        )

    preview_verified = bool(
        verified
        and not business_verified
        and not surface_verified
        and all(_step_preview_verified(step, latest.get(step.step_id)) for step in completed_steps)
    )
    action_verified = not reconciliation_required and (
        business_verified or surface_verified or preview_verified
    )
    approval_card = None
    clarification = None
    if status == "waiting_user":
        from app.application.workflow.approval_card import build_approval_card_payload

        waiting = [step for step in child.steps if step.status == "waiting_user"]
        question = next(
            (step for step in waiting if (step.tool_id, step.action) == ("clarify", "ask")), None
        )
        if question is not None:
            clarification = {
                **_safe_output(question.output),
                "run_id": child.run_id,
                "step_id": question.step_id,
            }
        waiting = [step for step in waiting if (step.tool_id, step.action) != ("clarify", "ask")]
        approval_card = (
            build_approval_card_payload(
                action="approval_pending",
                inner={
                    "run_id": child.run_id,
                    "plan_id": child.plan_id,
                    "intent": child.intent,
                    "blocking_nodes": [step.node_id for step in waiting],
                    "approval_required": True,
                    "approval_nodes": [
                        {
                            "step_id": step.step_id,
                            "node_id": step.node_id,
                            "tool_id": step.tool_id,
                            "action": step.action,
                            "params": _safe_output(step.params),
                        }
                        for step in waiting
                    ],
                    "todo": [
                        step.description or f"{step.tool_id}.{step.action}" for step in waiting
                    ],
                    "reason": "原任务的冻结业务操作需要用户审批",
                },
            )
            if waiting
            else None
        )
    message = str(
        child.error
        or (
            "业务回执已核验"
            if business_verified
            else "原页面操作已满足冻结验收条件，外部业务效果尚未独立核验"
            if surface_verified
            else "原原生预演已核验，外部业务效果尚未独立核验"
            if preview_verified
            else "原执行回执已核验，业务目标尚未独立核验"
            if verified
            else "业务任务尚未完成"
        )
    )
    if reconciliation_required:
        message = "原任务结果依赖缺少可核对回执，需先对账"
    elif execution is not None:
        message = _failed_step_detail(child) or message
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    recovery = {}
    if status in {"failed", "blocked"}:
        from app.application.agent_orchestrator.redecomposition import build_redecomposition_context

        recovery = {"recovery": _safe_output(build_redecomposition_context(child))}
    from app.infrastructure.xiaox.plan_selection import selection_receipt

    selection = selection_receipt(binding, child)
    return {
        "state_dimensions": run_state_dimensions(child),
        "success": action_verified or (control_only and not reconciliation_required),
        "verified": action_verified,
        "contract_checked": verified,
        **(
            {"execution_receipt_verified": True, "business_effect_verified": False}
            if verified and not business_verified
            else {}
        ),
        **({"verification_scope": "visible_page_assertion"} if surface_verified else {}),
        **({"verification_scope": "preview_only"} if preview_verified else {}),
        **recovery,
        **({"candidate_selection": selection} if selection is not None else {}),
        **(
            {
                "plan_revision": {
                    "version": revision["version"],
                    "superseded_step_ids": revision.get("superseded_step_ids", []),
                    "active_operations": [
                        {"node_id": item.node_id, "tool_id": item.tool_id, "action": item.action}
                        for item in active_plan_steps(child)
                    ],
                }
            }
            if revision.get("version", 0)
            else {}
        ),
        "status": status,
        "run_id": child.run_id,
        "task_id": call["child_task_id"],
        "child_updated_at": child.updated_at,
        "verification": _safe_output(verification),
        "result_manifest": result_manifest,
        "ai_cost_units_total": total_cost,
        "pending_approval": approval_card is not None,
        "approval_card": approval_card,
        "needs_user_input": clarification is not None,
        "clarification": clarification,
        "retryable": False,
        "reconciliation_required": reconciliation_required,
        **({"definitive_failure": True} if status == "failed" and execution is not None else {}),
        **({"execution": execution} if execution is not None else {}),
        "message": message,
        "tool_calls": [_safe_output(record.to_dict()) for record in latest.values()],
        "call_receipts": project_call_receipts(child),
        "artifacts": [_safe_output(artifact.to_dict()) for artifact in child.artifacts],
    }


def call_feedback(binding: XiaoxBinding, call_id: str) -> dict[str, Any]:
    """Give the existing SDK loop recovery choices from its original host receipt.

    This view grants no authority. Discovery and every proposed replacement
    still pass the ordinary live capability, budget and approval checks.
    """
    call = binding.metadata["calls"][call_id]
    receipt = call.get("receipt") or {}
    state = receipt_state(call)
    actions = ["task_evidence"]
    disposition = "reconcile_original"
    if receipt_verified(call):
        disposition = "continue_remaining_plan"
        actions.extend(("capability_search", "capability_describe", "execute_action"))
    elif state in WAITING_STATES:
        disposition = (
            "renew_authorization"
            if state == "waiting_auth"
            else "await_user_input"
            if receipt.get("needs_user_input")
            else "await_approval"
        )
    elif state in ACTIVE_STATES or receipt.get("status") == "claimed":
        disposition = "await_original_result"
    elif receipt_settled_failure(call):
        disposition = "replan_remaining"
        actions.extend(("capability_search", "capability_describe", "execute_action"))
    records = receipt.get("tool_calls") or []
    latest = records[-1] if records and isinstance(records[-1], dict) else {}
    details = latest.get("metadata") or {}
    task = binding.run.metadata.get("task_context") or {}
    return {
        "parent_run_id": binding.run_id,
        "task_id": str(task.get("task_id") or binding.run_id),
        "turn_id": str(task.get("turn_id") or binding.context.get("turn_id") or ""),
        "call_id": call_id,
        "child_run_id": str(call.get("child_run_id") or ""),
        "result_state": state,
        "disposition": disposition,
        "reason": str(receipt.get("message") or latest.get("error") or "")[:1000],
        "error_code": str(details.get("error_code") or receipt.get("error_code") or "")[:128],
        "error_type": str(details.get("error_type") or "")[:128],
        "allowed_actions": actions,
        "replay_original_call": False,
        "preserve_completed_steps": True,
        "authority_recheck_required": True,
    }


def action_parent(context: dict[str, Any]) -> tuple[XiaoxBindingStore, XiaoxBinding, Any] | None:
    """Resolve a child through host-owned SQL identity and the original call ledger."""
    if context.get("source") == "codex_runtime":
        raise PermissionError("原运行回执尚待迁移，不可绕过任务来源校验")
    if context.get("source") != "xiaox_runtime" or not context.get("parent_run_id"):
        return None
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        raise PermissionError("当前动作缺少原始持久任务登记")
    current = repository.get(str(context.get("run_id") or ""))
    parent = repository.get(str(context["parent_run_id"]))
    stored = (current.metadata.get("runtime_context") or {}) if current else {}
    if (
        current is None
        or parent is None
        or parent.metadata.get("runtime_type") != "xiaox"
        or current.user_id != parent.user_id
        or parent.user_id != str(context.get("user_id"))
        or tenant_id_of_run(current) != tenant_id_of_run(parent)
        or str(tenant_id_of_run(parent)) != str(context.get("tenant_id"))
        or mod_id_of_run(current) != mod_id_of_run(parent)
        or mod_id_of_run(current)
        != str(context.get("mod_id") or context.get("active_mod_id") or "")
        or stored.get("parent_run_id") != parent.run_id
        or any(
            stored.get(key) != context.get(key)
            for key in ("_actor_authorization", "_mod_authorization")
        )
    ):
        raise PermissionError("当前动作不属于原账号、租户与 Mod 任务")
    binding = XiaoxBinding(parent)
    if binding.metadata.get("goal_digest") != XiaoxBindingStore._validate_goal(
        parent, binding.metadata
    ):
        raise PermissionError("原任务目标绑定已变化")
    calls = list((binding.metadata.get("calls") or {}).values())
    if not any(
        call.get("child_run_id") == current.run_id
        and call.get("child_task_id") == (current.metadata.get("task_context") or {}).get("task_id")
        for call in calls
    ):
        raise PermissionError("当前动作没有原任务登记凭据")
    return XiaoxBindingStore(repository), binding, current


def browser_action_receipts(context: dict, tool_id: str) -> list[dict[str, Any]]:
    """Only verified prior actions may supply session generations or page evidence."""
    parent = action_parent(context)
    if parent is None:
        return []
    store, binding, current = parent
    records: dict[str, dict] = {}
    for identity, call in (binding.metadata.get("calls") or {}).items():
        child_id = str(call.get("child_run_id") or "")
        if call.get("tool_id") != tool_id or not child_id or child_id == current.run_id:
            continue
        if child_id in records:
            records[child_id]["call_ids"].append(identity)
            continue
        receipt = read_call_receipt(store, binding, call)
        if receipt.get("verified") is not True:
            continue
        child = store.repository.get(child_id)
        if child is None:
            raise PermissionError("已核验浏览器动作的原始任务不可用")
        step = child.steps[0]
        record = next(
            record for record in reversed(child.tool_calls) if record.step_id == step.step_id
        )
        records[child_id] = {
            "call_ids": [identity],
            "child": child,
            "step": step,
            "record": record,
            "created_at": call["created_at"],
        }
    return sorted(records.values(), key=lambda item: item["created_at"])


def read_action_artifact(file_path: str, context: dict[str, Any]) -> tuple[bytes, str] | None:
    """Open a verified prior child artifact through the same parent's durable calls."""
    match = re.fullmatch(
        r"/api/agent/runs/([A-Za-z0-9_-]{1,160})/artifacts/([A-Za-z0-9_-]{1,160})",
        file_path,
    )
    if match is None or not context.get("parent_run_id"):
        return None
    from app.application.agent_orchestrator.artifact_files import (
        artifact_path,
        read_verified_run_file,
    )
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    _bound_actor(context)
    parent = action_parent(context)
    if parent is None:
        return None
    store, binding, _current = parent
    calls = list((binding.metadata.get("calls") or {}).values())
    source = next((call for call in calls if call.get("child_run_id") == match[1]), None)
    if source is None:
        raise PermissionError("产物来源不属于原任务的已登记动作")
    receipt = read_call_receipt(store, binding, source)
    if receipt.get("verified") is not True:
        raise PermissionError("原动作产物尚未核验，不可作为新动作输入")
    artifact = next(
        (row for row in receipt["artifacts"] if row.get("artifact_id") == match[2]), None
    )
    if artifact is None or artifact.get("uri") != file_path:
        raise PermissionError("产物引用与原动作回执不一致")
    return read_verified_run_file(match[1], artifact), artifact_path(match[1], match[2]).suffix


def attach_verified_child_artifacts(
    store: XiaoxBindingStore, run: AgentRun, rows: Iterable[dict[str, Any]]
) -> None:
    """Expose only the artifacts proven by the original owned child's receipt."""
    from app.domain.task_lifecycle.agent_runtime_results import verified_receipt_artifacts

    known = {(artifact.artifact_id, artifact.uri) for artifact in run.artifacts}
    seen: set[str] = set()
    for row in rows:
        child_id = str(row.get("child_run_id") or "")
        if not child_id or child_id in seen:
            continue
        seen.add(child_id)
        proven = {
            (item["artifact_id"], item["uri"]) for item in verified_receipt_artifacts([row])
        } - known
        if not proven:
            continue
        child = store.repository.get(child_id)
        if (
            child is None
            or child.user_id != run.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(run)
            or mod_id_of_run(child) != mod_id_of_run(run)
        ):
            continue
        for artifact in child.artifacts:
            identity = (artifact.artifact_id, artifact.uri)
            if identity in proven and identity not in known:
                copied = copy.deepcopy(artifact)
                copied.metadata = {**copied.metadata, "skip_dataset_ingest": True}
                run.artifacts.append(copied)
                known.add(identity)
                run.metadata["artifact_count"] = len(run.artifacts)


def sync_child_artifacts(store: XiaoxBindingStore, run_id: str, child_run_id: str) -> None:
    def attach(run: AgentRun, metadata: dict[str, Any]) -> None:
        attach_verified_child_artifacts(
            store,
            run,
            (
                row
                for row in (metadata.get("calls") or {}).values()
                if row.get("child_run_id") == child_run_id
            ),
        )

    store.update(run_id, attach, skip_unchanged=True)


def refresh_receipt_snapshot(store: XiaoxBindingStore, run_id: str) -> list[dict[str, Any]]:
    """Collect the bound result tree and publish one observation against the original call set."""
    from app.application.agent_orchestrator.run_audit_scope import artifact_conflict_owners
    from app.infrastructure.xiaox.lifecycle import fold_runtime_time
    from app.infrastructure.xiaox.qualification import apply_record_call

    binding = store.get(run_id)
    original = binding.metadata
    store._validate_goal(binding.run, original)
    calls = original.get("calls", {})
    identities = (
        "child_task_id",
        "child_run_id",
        "fingerprint",
        "tool_id",
        "action",
        "params",
        "generation",
        "goal_node_id",
        "hierarchy_plan_version",
        "hierarchy_parent_node_id",
        "narrowed_allowed_actions",
        "context_keys",
    )
    observed: dict[str, dict[str, Any]] = {}
    representatives: dict[str, tuple[str, dict[str, Any]]] = {}
    aliases: dict[str, list[str]] = {}
    for call_id in sorted(calls, key=lambda key: (calls[key].get("created_at", ""), key)):
        call = calls[call_id]
        task_id = call["child_task_id"]
        aliases.setdefault(task_id, []).append(call_id)
        if task_id in representatives:
            prior = representatives[task_id][1]
            if any(call.get(key) != prior.get(key) for key in identities):
                raise XiaoxBindingError("evidence_mismatch", "重复调用的原任务与成果身份冲突")
        else:
            representatives[task_id] = (call_id, call)
            observed[task_id] = read_call_receipt(store, binding, call)

    # Different branches may not count the same original result twice or
    # publish different bytes under one artifact identity. Preserve both
    # observations and their affected identities; never choose a winner.
    source_owners: dict[str, str] = {}
    conflicts: dict[str, list[dict[str, Any]]] = {}
    for task_id, receipt in observed.items():
        for source in (receipt.get("result_manifest") or {}).get("sources", []):
            identity = source["run_id"]
            if identity in source_owners and source_owners[identity] != task_id:
                detail = {"code": "result_branch_overlap", "run_ids": [identity]}
                for owner in (task_id, source_owners[identity]):
                    conflicts.setdefault(owner, []).append(detail)
            source_owners[identity] = task_id
    artifact_conflicts = artifact_conflict_owners(
        (task_id, source["artifacts"])
        for task_id, receipt in observed.items()
        for source in (receipt.get("result_manifest") or {}).get("sources", [])
    )
    for uri, owners in artifact_conflicts.items():
        detail = {
            "code": "artifact_content_conflict",
            "run_ids": sorted({observed[owner]["run_id"] for owner in owners}),
            "uri": uri,
        }
        for owner in owners:
            conflicts.setdefault(owner, []).append(detail)
    for task_id, details in conflicts.items():
        receipt = observed[task_id]
        manifest = receipt["result_manifest"]
        affected = set(manifest["affected_run_ids"]) | {receipt["run_id"]}
        affected.update(identity for detail in details for identity in detail["run_ids"])
        manifest.update(
            complete=False,
            state="unknown",
            conflicts=sorted(manifest["conflicts"] + details, key=canonical_digest),
            affected_run_ids=sorted(affected),
            preserved_run_ids=sorted(set(manifest["preserved_run_ids"]) - affected),
        )
        manifest["digest"] = canonical_digest(
            {key: value for key, value in manifest.items() if key != "digest"}
        )
        receipt.update(
            success=False,
            verified=False,
            status="unknown",
            reconciliation_required=True,
            error_code="result_conflict",
            message="子任务成果冲突，保留原始回执并等待局部修复",
        )

    def collect(run: AgentRun, metadata: dict[str, Any]) -> None:
        store._validate_goal(run, metadata)
        if metadata.get("generation") != original.get("generation"):
            raise XiaoxBindingError("binding_conflict", "成果收集期间执行代次已变化")
        current = metadata.get("calls", {})
        if set(current) != set(calls):
            raise XiaoxBindingError("binding_conflict", "成果收集期间预期子任务集合已变化")
        for call_id, call in calls.items():
            if any(current[call_id].get(key) != call.get(key) for key in identities):
                raise XiaoxBindingError("evidence_mismatch", "成果收集期间原调用身份已变化")
        # One pure metadata CAS for the complete observation. It retains
        # newer receipts and settles each aliased original task only once.
        for task_id, (call_id, _) in representatives.items():
            receipt = observed[task_id]
            apply_record_call(
                store,
                run,
                metadata,
                call_id,
                child_run_id=receipt.get("run_id", ""),
                receipt=receipt,
                observed_aliases=aliases[task_id],
            )
        fold_runtime_time(store.repository, run, metadata)
        attach_verified_child_artifacts(store, run, current.values())

    saved = store.update(run_id, collect, skip_unchanged=True).metadata.get("calls", {})
    return [
        {"call_id": call_id, **saved[call_id]}
        for call_id in sorted(saved, key=lambda key: (saved[key].get("created_at", ""), key))
    ]


def tool_observation(name: str, result: dict[str, Any]) -> dict[str, Any]:
    if name != "execute_action":
        return result
    # Compare business facts in the full tool output, not fresh IDs or timestamps.
    return {
        **{
            key: result.get(key)
            for key in ("success", "verified", "status", "execution", "error_code", "artifacts")
        },
        "tool_calls": [
            {key: row.get(key) for key in ("tool_id", "action", "params", "output", "status")}
            for row in result.get("tool_calls") or []
        ],
    }
