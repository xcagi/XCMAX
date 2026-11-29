"""Observe an original external receipt without sending or restarting its work."""

from __future__ import annotations

from typing import Any

from app.application.agent_orchestrator.business_action_ledger import canonical_hash


def report(status, code, **evidence) -> dict[str, Any]:
    return {
        "status": status,
        "code": code,
        "checks": [
            {
                "check_id": "external_receipt",
                "source": "super_employee_outbox",
                "status": "passed"
                if status == "verified"
                else "failed"
                if status == "failed"
                else "unavailable",
                "evidence": evidence,
            }
        ],
    }


def observe_remote(service, *, run, step, call, original, receipt) -> dict[str, Any] | None:
    dispatcher = receipt.get("dispatcher")
    if dispatcher not in {"mobile_relay", "para_api"}:
        return None
    task_id = str(receipt.get("task_id") or "")
    if not task_id or receipt.get("accepted") is not True:
        return report(
            "inconclusive", "external_result_pending", request_id=step.params["request_id"]
        )
    if dispatcher == "mobile_relay":
        from app.application.super_employee.relay import ORIGIN_KEY, claim_allowed, result_matches
        from app.domain.shared_services.mobile_relay_service import MobileRelayService

        task = MobileRelayService().get_task(user_id=int(run.user_id), task_id=task_id)
        origin = ((task or {}).get("payload") or {}).get(ORIGIN_KEY) or {}
        if (
            not task
            or task.get("relay_id") != receipt.get("relay_id")
            or (origin.get("run_id"), origin.get("step_id"), origin.get("call_id"))
            != (run.run_id, step.step_id, call.call_id)
            or not claim_allowed(task)
        ):
            return report("inconclusive", "external_relay_identity_unavailable")
        state = str(task.get("status") or "unknown")
        if state not in {"completed", "failed", "cancelled"}:
            return report(
                "inconclusive", "external_result_pending", task_id=task_id, external_status=state
            )
        result = task.get("result") or {}
        if not result_matches(task, result, {"mobile_user_id": int(run.user_id)}):
            return report("inconclusive", "external_relay_result_mismatch")
        if state != "completed" or result.get("ok") is False or result.get("e2ee_error"):
            return report("failed", "external_tool_failed", task_id=task_id, external_status=state)
        if not task.get("completed_at"):
            return report("inconclusive", "external_relay_result_unfinished")
        return report(
            "verified",
            "external_relay_receipt_verified",
            task_id=task_id,
            result_sha256=canonical_hash(result),
            origin_sha256=canonical_hash(origin),
            completion_scope="external_tool_receipt",
        )

    from app.application.super_employee.dispatch import _digest

    plan, devices = receipt.get("plan"), receipt.get("devices")
    if (
        not isinstance(plan, list)
        or not plan
        or receipt.get("plan_sha256") != _digest(plan)
        or not isinstance(devices, list)
        or len(plan) != len(devices)
        or any(
            not isinstance(item, dict)
            or not isinstance(device, dict)
            or not device.get("subtask_id")
            or device.get("device_id") != (item.get("body") or {}).get("device_id")
            or not item.get("client_request_id")
            for item, device in zip(plan, devices, strict=True)
        )
    ):
        return report("inconclusive", "external_para_plan_unavailable")
    observed = service.read_dispatch_receipt(
        user_id=int(run.user_id), request_id=step.params["request_id"], task_id=task_id
    )
    dispatch = (observed or {}).get("dispatch") or {}
    if (
        dispatch.get("request_id") != step.params["request_id"]
        or dispatch.get("task_id") != task_id
        or dispatch.get("dispatcher") != "para_api"
        or dispatch.get("devices") != devices
    ):
        return report("inconclusive", "external_para_identity_unavailable")
    state = str(dispatch.get("status") or "unknown")
    if state in {"failed", "cancelled"}:
        return report("failed", "external_tool_failed", task_id=task_id, external_status=state)
    if state != "completed" or dispatch.get("reconciliation_required") is True:
        return report(
            "inconclusive", "external_result_pending", task_id=task_id, external_status=state
        )
    return report(
        "verified",
        "external_para_receipt_verified",
        task_id=task_id,
        plan_sha256=receipt["plan_sha256"],
        devices_sha256=canonical_hash(devices),
        receipt_sha256=canonical_hash(observed),
        completion_scope="external_tool_receipt",
    )
