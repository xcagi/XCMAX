"""Tenant checks for child results and run audit access."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.domain.task_lifecycle.results import verification_supports_business_completion
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.domain.task_lifecycle.subtask_contract import SubtaskContract


def bound_child_run_ids(parent: Any) -> list[str]:
    """Read registered links, never infer children from an employee or task title."""
    children = parent.metadata.get("child_results") or {}
    runtime = parent.metadata.get("xiaox_runtime") or {}
    calls = runtime.get("calls") or {} if isinstance(runtime, dict) else {}
    identities = list(children) if isinstance(children, dict) else []
    if isinstance(calls, dict):
        identities.extend(
            row.get("child_run_id") for row in calls.values() if isinstance(row, dict)
        )
    return list(dict.fromkeys(value for value in identities if isinstance(value, str) and value))


def contracted_child_identity(
    parent: Any, child: Any, *, check_goal: bool = True
) -> SubtaskContract:
    """Validate the frozen host contract against both current SQL run identities."""
    from app.application.agent_orchestrator.subtask_contracts import validate_subtask_binding
    from app.application.agent_orchestrator.task_context import task_context_of

    contract = validate_subtask_binding(child, parent, current_goal=check_goal)
    parent_task = task_context_of(parent)
    child_task = task_context_of(child)
    context = child.metadata.get("runtime_context") or {}
    scope = _result_scope(parent)
    if (
        scope is None
        or scope != _result_scope(child)
        or (contract.owner_id, contract.tenant_id, contract.mod_id) != scope
        or contract.task_id != child_task.get("task_id")
        or (context.get("task_id") and context["task_id"] != contract.task_id)
        or context.get("parent_run_id") != parent.run_id
        or contract.parent_task_id != parent_task.get("task_id")
        or context.get("parent_task_id") != contract.parent_task_id
        or contract.root_run_id != parent_task.get("root_run_id")
        or child_task.get("root_run_id") != contract.root_run_id
    ):
        raise ValueError("subtask_contract_identity_changed")
    snapshots = parent.metadata.get("child_results") or {}
    snapshot = snapshots.get(child.run_id) if isinstance(snapshots, dict) else None
    if isinstance(snapshot, dict) and snapshot.get("contract_digest") not in (
        None,
        contract.digest,
    ):
        raise ValueError("subtask_contract_binding_changed")
    return contract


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
    return (owner, tenant, mod) if owner and tenant else None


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
    contract = None
    if "subtask_contract" in child.metadata:
        try:
            contract = contracted_child_identity(parent, child)
        except ValueError:
            return False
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
        **(
            {
                "task_id": contract.task_id,
                "contract_digest": contract.digest,
                "contract_revision": contract.revision,
            }
            if contract is not None
            else {}
        ),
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
            contracted = child is not None and "subtask_contract" in child.metadata
            if (
                child is None
                or child.run_id != run_id
                or parent_scope is None
                or child_scope is None
                or parent_scope != child_scope
                or context.get("parent_run_id") != parent.run_id
                or (
                    require_verified_completion
                    and not contracted
                    and (
                        context.get("parent_task_id")
                        != (parent.metadata.get("task_context") or {}).get("task_id")
                        or context.get("employee_id") != parent.metadata.get("admin_employee_id")
                    )
                )
            ):
                continue
            contract = contracted_child_identity(parent, child) if contracted else None
            if contract is not None and (
                not isinstance(children.get(run_id), dict)
                or children[run_id].get("contract_digest") != contract.digest
            ):
                continue
            state = child_result_state(child)
            business_verified = False
            if state == "completed":
                if contract is not None:
                    from app.domain.task_lifecycle.subtask_contract import validate_contract_output

                    validate_contract_output(contract, child.final_output)
                if not _independently_verified_child(
                    child, read_run, contracted=contracted, require_business_completion=False
                ):
                    continue
                from app.application.agent_orchestrator.result_verification import (
                    summarize_verification,
                )

                business_verified = (
                    isinstance(child.metadata.get("xiaox_runtime"), dict) and contracted
                ) or verification_supports_business_completion(summarize_verification(child))
            projected[run_id] = {
                "status": state,
                "execution_state": state,
                "success": state == "completed" and business_verified,
                "final_output": child.final_output,
                "source": "child_run",
                "run_id": child.run_id,
                "parent_run_id": parent.run_id,
                "parent_task_id": context.get("parent_task_id"),
                "tenant_id": child_scope[1],
                "employee_id": context.get("employee_id"),
                **(
                    {
                        "execution_receipt_verified": True,
                        "business_effect_verified": business_verified,
                    }
                    if state == "completed"
                    else {}
                ),
                **(
                    {"task_id": contract.task_id, "contract_digest": contract.digest}
                    if contract is not None
                    else {}
                ),
                **(
                    {"requires_reconciliation": True, "retryable": False}
                    if state == "unknown"
                    else {}
                ),
            }
        except RECOVERABLE_ERRORS:
            continue
    return projected


def _independently_verified_child(
    child: Any,
    read_run: Callable[[str], Any],
    *,
    contracted: bool,
    require_business_completion: bool = True,
    readback_failure: dict[str, Any] | None = None,
) -> bool:
    """Reject unverified children; optionally retain the fresh readback denial code."""
    if contracted and isinstance(child.metadata.get("xiaox_runtime"), dict):
        from app.application.agent_orchestrator.subtask_contracts import (
            native_child_result_verified,
        )

        return bool(native_child_result_verified(child, read_run))
    from app.application.agent_orchestrator.clarification import control_verification_report
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        summarize_verification,
        verified_step_output,
        verify_step_result,
    )
    from app.application.agent_orchestrator.task_background import task_execution_context

    if not child.steps or not summarize_verification(child)["accepted"]:
        return False
    outputs = {}
    for step in child.steps:
        if step.status == "skipped":
            continue
        if step.status != "completed":
            return False
        # Compare the original verified projection before a fresh readback adds
        # a new observation timestamp to the in-memory verification report.
        outputs[step.node_id] = verified_step_output(child, step)
        call = latest_step_call(child, step)
        if call is None:
            if not control_verification_report(child, step):
                return False
        else:
            observed = {
                **(child.metadata.get("runtime_context") or {}),
                **task_execution_context(child, step),
                "run_id": child.run_id,
                "step_id": step.step_id,
                "node_id": step.node_id,
            }
            checked = verify_step_result(run=child, step=step, call=call, context=observed)
            if not checked.get("accepted") and readback_failure is not None:
                readback_failure.update(checked)
            if not checked.get("accepted") or (
                require_business_completion
                and not verification_supports_business_completion(checked)
            ):
                return False
    if require_business_completion and not verification_supports_business_completion(
        summarize_verification(child)
    ):
        return False
    if not contracted:
        return True
    # A later summary cannot invent data or files outside those original calls.
    artifacts = [artifact.to_dict() for artifact in child.artifacts]
    if (
        child.final_output.get("node_outputs") != outputs
        or child.final_output.get("artifacts", []) != artifacts
    ):
        return False
    checks = [
        check
        for call in child.tool_calls
        for check in (call.metadata.get("verification") or {}).get("checks", [])
        if isinstance(check, dict)
    ]
    for artifact in artifacts:
        if artifact.get("artifact_type") not in {"file", "office_document"}:
            continue
        if not any(
            check.get("source") == "run_artifact"
            and check.get("status") == "passed"
            and (check.get("evidence") or {}).get("artifact_id") == artifact["artifact_id"]
            and (check.get("evidence") or {}).get("sha256")
            == (artifact.get("metadata") or {}).get("sha256")
            for check in checks
        ):
            return False
    return True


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
