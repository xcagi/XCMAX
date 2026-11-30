"""Tenant checks for child results and run audit access."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS


def _result_scope(run: Any) -> tuple[str, str, str] | None:
    context = run.metadata.get("runtime_context") or {}
    if not isinstance(context, dict):
        return None
    binding = context.get("_mod_authorization") or {}
    if not isinstance(binding, dict):
        return None
    owner, tenant = str(run.user_id or ""), str(context.get("tenant_id") or "")
    mod = str(binding.get("mod_id") or context.get("mod_id") or "")
    if context.get("mod_id") and binding.get("mod_id") and str(context["mod_id"]) != mod:
        return None
    return (owner, tenant, mod) if owner and "tenant_id" in context else None


def attach_child_result(parent: Any, child: Any) -> bool:
    """Attach a snapshot only for the same authenticated owner, tenant and Mod."""
    scope = _result_scope(parent)
    child_context = child.metadata.get("runtime_context") or {}
    if (
        scope is None
        or scope != _result_scope(child)
        or child.run_id == parent.run_id
        or child_context.get("parent_run_id") != parent.run_id
    ):
        return False
    previous = (parent.metadata.get("child_results") or {}).get(child.run_id) or {}
    parent.metadata.setdefault("child_results", {})[child.run_id] = {
        "status": child.status,
        "final_output": copy.deepcopy(child.final_output),
        "parent_task_id": child_context.get("parent_task_id"),
        "parent_run_id": child_context.get("parent_run_id"),
        "tenant_id": scope[1],
        "user_id": scope[0],
        "mod_id": scope[2],
        "source": "snapshot",
        "employee_id": child_context.get("employee_id"),
        **{key: previous[key] for key in ("budget_units", "contract_sha256") if key in previous},
    }
    return True


def child_result_state(child: Any) -> str:
    """Classify the original child without confusing a known wait with an unknown effect."""
    from app.application.agent_orchestrator.trace_payloads import _payload_status
    from app.domain.task_lifecycle.results import execution_result_pending_state

    outputs = {
        "final_output": child.final_output,
        "outputs": [step.output for step in child.steps],
    }
    state = execution_result_pending_state(outputs) or _payload_status(
        {"agent_status": child.status, **outputs}
    )
    recovery = child.metadata.get("recovery")
    if state == "unknown" or (
        isinstance(recovery, dict) and recovery.get("state") == "manual_reconciliation_required"
    ):
        return "unknown"
    if child.status in {"cancelled", "rejected", "paused"}:
        return str(child.status)
    if state == "waiting_user":
        waiting = next((step for step in child.steps if step.status == "waiting_user"), None)
        return (
            "waiting_input"
            if waiting is None or waiting.tool_id == "clarify"
            else "waiting_approval"
        )
    return state


def project_child_results(
    parent: Any,
    read_run: Callable[[str], Any],
    *,
    require_verified_completion: bool = False,
) -> dict[str, Any]:
    """Refresh only already bound children; missing or out-of-scope receipts stay unknown."""
    children = parent.metadata.get("child_results") or {}
    parent_scope = _result_scope(parent)
    projected: dict[str, Any] = {}
    for run_id in children if isinstance(children, dict) else ():
        unknown = {
            "status": "unknown",
            "execution_state": "unknown",
            "success": False,
            "final_output": {},
            "source": "child_run_unavailable",
            "retryable": False,
            "requires_reconciliation": True,
            "parent_run_id": parent.run_id,
        }
        projected[run_id] = unknown
        try:
            child = read_run(str(run_id))
            context = child.metadata.get("runtime_context") or {} if child is not None else {}
            child_scope = _result_scope(child) if child is not None else None
            if (
                child is None
                or child.run_id != run_id
                or parent_scope is None
                or child_scope is None
                or parent_scope != child_scope
                or context.get("parent_run_id") != parent.run_id
                or (
                    require_verified_completion
                    and (
                        context.get("parent_task_id")
                        != (parent.metadata.get("task_context") or {}).get("task_id")
                        or context.get("employee_id") != parent.metadata.get("admin_employee_id")
                    )
                )
            ):
                continue
            state = child_result_state(child)
            if state == "completed" and require_verified_completion:
                from app.application.agent_orchestrator.result_verification import (
                    latest_step_call,
                    summarize_verification,
                    verify_step_result,
                )
                from app.application.agent_orchestrator.task_background import (
                    task_execution_context,
                )

                if not summarize_verification(child)["accepted"]:
                    continue
                accepted = bool(child.steps)
                for step in child.steps:
                    call = latest_step_call(child, step)
                    observed = {
                        **(child.metadata.get("runtime_context") or {}),
                        **task_execution_context(child, step),
                        "run_id": child.run_id,
                        "step_id": step.step_id,
                        "node_id": step.node_id,
                    }
                    if call is None or not verify_step_result(
                        run=child, step=step, call=call, context=observed
                    ).get("accepted"):
                        accepted = False
                        break
                if not accepted:
                    continue
            projected[run_id] = {
                "status": state,
                "execution_state": state,
                "success": state == "completed",
                "final_output": child.final_output,
                "source": "child_run",
                "run_id": child.run_id,
                "parent_run_id": parent.run_id,
                "parent_task_id": context.get("parent_task_id"),
                "tenant_id": child_scope[1],
                "employee_id": context.get("employee_id"),
                **(
                    {"requires_reconciliation": True, "retryable": False}
                    if state == "unknown"
                    else {}
                ),
            }
        except RECOVERABLE_ERRORS:
            continue
    return projected


def read_run_audit(run: Any, *, reader_tenant: str) -> dict[str, Any] | None:
    """Ordinary users cannot read another tenant's tool audit."""
    owner = str((run.metadata.get("runtime_context") or {}).get("tenant_id") or "")
    if not owner or str(reader_tenant) != owner:
        return None
    return {
        "run_id": run.run_id,
        "tenant_id": owner,
        "events": [event.to_dict() for event in run.events],
    }


def mutate_run_audit(run: Any, *, reader_tenant: str, message: str) -> bool:
    """Refuse writes to another tenant's audit log."""
    if read_run_audit(run, reader_tenant=reader_tenant) is None:
        return False
    run.add_event("audit.note", message, {"tenant_id": str(reader_tenant)})
    return True
