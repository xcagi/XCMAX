"""失败后的补偿执行（saga 的最小实现）。

补偿动作只能来自受信的风险注册表（``action_spec.compensate``），不接受模型在
计划里自带的补偿声明，避免失败后执行未经审批的写操作。默认开启，可用
``XCAGI_COMPENSATION=0`` 全局停用，或在计划元数据里显式写
``{"compensation": false}`` 跳过。

声明形如::

    "compensate": {
        "tool_id": "customers",
        "action": "delete",
        "params": {"force": false},
        "params_from": {"local_key": "compensation_param"},
        "params_from_output": {"id": ["id", "data.id"]},
    }

``params_from`` 从步骤入参取值；``params_from_output`` 从步骤输出取值，支持
点路径与候选列表（按顺序取第一个命中的非空值）。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
from app.application.workflow.workflow_types import PlanGraph
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

ExecuteFn = Callable[[str, str, dict[str, Any]], dict[str, Any]]

_MISSING = object()


def compensation_enabled(plan: PlanGraph | None) -> bool:
    """服务端开关优先；计划元数据只能显式关闭。"""
    if plan is None:
        return False
    raw = str(os.environ.get("XCAGI_COMPENSATION") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    metadata = getattr(plan, "metadata", None)
    if isinstance(metadata, dict) and metadata.get("compensation") is False:
        return False
    return True


def _spec_for(tool_id: str, action: str) -> dict[str, Any] | None:
    try:
        from app.domain.autonomy.autonomy_guard import get_autonomy_guard

        spec = get_autonomy_guard().get_action_spec(tool_id, action) or {}
    except RECOVERABLE_ERRORS:
        return None
    compensate = spec.get("compensate")
    return compensate if isinstance(compensate, dict) else None


def _lookup_path(source: Any, path: str) -> Any:
    current = source
    for part in str(path).split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _resolve_output_value(output: Any, spec: Any) -> Any:
    paths = spec if isinstance(spec, (list, tuple)) else [spec]
    for path in paths:
        value = _lookup_path(output, str(path))
        if value is not _MISSING and value not in (None, ""):
            return value
    return _MISSING


def _compensation_params(
    compensate: dict[str, Any],
    step_params: dict[str, Any],
    step_output: Any,
) -> dict[str, Any]:
    params = dict(compensate.get("params") or {})
    mapping = compensate.get("params_from")
    if isinstance(mapping, dict):
        for source, target in mapping.items():
            if source in step_params:
                params[str(target)] = step_params[source]
    output_mapping = compensate.get("params_from_output")
    if isinstance(output_mapping, dict):
        for target, source in output_mapping.items():
            value = _resolve_output_value(step_output, source)
            if value is not _MISSING:
                params[str(target)] = value
    return params


def run_compensations(
    run: AgentRun,
    *,
    plan: PlanGraph | None,
    execute: ExecuteFn,
    runtime_context: dict[str, Any],
    node_ids: set[str] | None = None,
    persist: Callable[[AgentRun], Any] | None = None,
) -> list[dict[str, Any]]:
    """按逆序补偿已完成的非幂等步骤；失败只记录，不改变原始失败结论。"""
    if not compensation_enabled(plan):
        return []
    done = list(run.metadata.get("compensated_node_ids") or [])
    history = list(run.metadata.get("compensation_results") or [])
    attempted = {item.get("node_id"): item for item in history if isinstance(item, dict)}
    executed: list[dict[str, Any]] = []
    for step in reversed(tuple(run.steps)):
        if (
            step.status != "completed"
            or step.node_id in done
            or step.node_id.startswith("compensation_")
            or (node_ids is not None and step.node_id not in node_ids)
        ):
            continue
        prior = attempted.get(step.node_id)
        original_undo = any(
            item.node_id.startswith("compensation_") and item.depends_on == [step.step_id]
            for item in run.steps
        )
        if prior and prior.get("outcome") != "not_started" and not original_undo:
            # An attempt is not completion, and a lost/failed receipt is not
            # authority to issue another undo. Reconcile the original call.
            continue
        if step.idempotent:
            continue
        compensate = _spec_for(step.tool_id, step.action)
        if compensate is None:
            continue
        tool_id = str(compensate.get("tool_id") or step.tool_id)
        action = str(compensate.get("action") or "")
        if not action:
            continue
        params = _compensation_params(compensate, dict(step.params or {}), step.output)
        params["_runtime_context"] = dict(runtime_context or {})
        record: dict[str, Any] = {
            "node_id": step.node_id,
            "step_id": step.step_id,
            "tool_id": tool_id,
            "action": action,
        }
        if persist is not None and not original_undo:
            intent = {
                **record,
                "success": False,
                "outcome": "unknown",
                "error_code": "compensation_receipt_pending",
            }
            history.append(intent)
            run.metadata["compensation_results"] = history
            run.add_event("compensation.started", "已保留补偿尝试，等待原调用回执", intent)
            persist(run)
        try:
            result = execute(tool_id, action, params)
            record["success"] = (result or {}).get("success") is True
            record["error_code"] = str((result or {}).get("error_code") or "")
            record["reconciliation_required"] = bool((result or {}).get("reconciliation_required"))
            record["message"] = str((result or {}).get("message") or "")[:200]
            record["outcome"] = str(
                (result or {}).get("outcome") or ("completed" if record["success"] else "unknown")
            )
            for key in ("compensation_step_id", "call_id", "verification"):
                if key in (result or {}):
                    record[key] = result[key]
        except WorkerLeaseLost:
            raise
        except RECOVERABLE_ERRORS as exc:
            logger.warning("补偿执行失败：%s.%s %s", tool_id, action, exc)
            record.update(success=False, outcome="unknown", message=f"补偿执行失败：{exc}")
        if record == prior:
            continue
        executed.append(record)
        if record["success"]:
            done.append(step.node_id)
        history.append(record)
        run.add_event("compensation.executed", "执行失败补偿", record)
        run.metadata["compensated_node_ids"] = done
        run.metadata["compensation_results"] = history
        if persist is not None:
            persist(run)
    if executed:
        run.metadata["compensated_node_ids"] = done
        run.metadata["compensation_results"] = history
    return executed


def plan_parallel_enabled() -> bool:
    """只读且幂等的独立节点允许同层并行；写节点仍由读写闸门与串行调度约束。"""
    raw = str(os.environ.get("XCAGI_PLAN_PARALLEL") or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def execute_authorized_compensation(
    orchestrator: Any,
    run: AgentRun,
    tool_id: str,
    action: str,
    params: dict[str, Any],
    *,
    runtime_context: dict[str, Any],
    source_step_id: str = "",
) -> dict[str, Any]:
    """Undo is a new action, not authority inherited from an approved create."""
    from app.application.agent_orchestrator.budget import budget_exceeded_payload
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.run_models import AgentStep
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import validate_tool_call

    pending_undo = None
    if source_step_id:
        from app.application.agent_orchestrator.result_verification import (
            latest_step_call,
            verified_effect_receipt,
        )

        saved = [
            item
            for item in run.steps
            if item.node_id.startswith("compensation_") and item.depends_on == [source_step_id]
        ]
        if len(saved) > 1:
            return {
                "success": False,
                "outcome": "unknown",
                "reconciliation_required": True,
                "error_code": "compensation_identity_ambiguous",
            }
        if saved:
            if (
                saved[0].attempt_count
                or saved[0].started_at
                or saved[0].finished_at
                or saved[0].output
                or saved[0].status not in {"pending", "waiting_user"}
                or latest_step_call(run, saved[0]) is not None
            ):
                return _verified_compensation_result(run, saved[0], runtime_context)
            pending_undo = saved[0]
        source = next((item for item in run.steps if item.step_id == source_step_id), None)
        if source is None or not verified_effect_receipt(run, source):
            return {
                "success": False,
                "outcome": "not_started",
                "error_code": "compensation_original_unsettled",
            }

    concrete = dict(params)
    concrete.pop("_runtime_context", None)
    validation = validate_tool_call(tool_id, action, concrete)
    if not validation.ok or validation.spec is None:
        return {
            "success": False,
            "error_code": "compensation_contract_invalid",
            **({"outcome": "not_started"} if source_step_id else {}),
        }
    spec = validation.spec
    context = dict(runtime_context)
    denial = actor_tool_denial(tool_id, spec.action, context, concrete)
    if denial is not None:
        return {**denial, **({"outcome": "not_started"} if source_step_id else {})}
    identity_fields = {
        "run_id": run.run_id,
        "tool_id": tool_id,
        "action": spec.action,
        "params": concrete,
    }
    if source_step_id:
        identity_fields["source_step_id"] = source_step_id
    identity = canonical_hash(identity_fields)
    step = AgentStep(
        node_id=f"compensation_{identity}",
        step_id=f"step_compensation_{identity}",
        tool_id=tool_id,
        action=spec.action,
        params=concrete,
        risk=spec.risk,
        idempotent=bool(spec.idempotent),
        depends_on=[source_step_id] if source_step_id else [],
    )
    if pending_undo is not None:
        if any(
            getattr(step, key) != getattr(pending_undo, key)
            for key in (
                "step_id",
                "node_id",
                "tool_id",
                "action",
                "params",
                "risk",
                "idempotent",
                "depends_on",
            )
        ):
            return {
                "success": False,
                "outcome": "not_started",
                "error_code": "compensation_contract_changed",
            }
        step = pending_undo
    from app.application.agent_orchestrator.approval_grant import approval_scope_matches

    decision = getattr(orchestrator, "auto_execution_decision", None)
    automatic = (
        bool(decision(step, context))
        if callable(decision)
        else bool(orchestrator._can_auto_execute(step))
    )
    approved = bool(source_step_id and approval_scope_matches(run, step))
    # The original step/plan's approval does not approve a compensating delete.
    # Never mint approval or call the unguarded business-dispatch facade here.
    if not (automatic or approved):
        intent = run.metadata.get("dependency_compensation") or {}
        if (
            source_step_id
            and intent.get("state") == "running"
            and source_step_id in {target.get("step_id") for target in intent.get("targets") or []}
        ):
            if pending_undo is None:
                run.steps.append(step)
            step.status, run.status = "waiting_user", "waiting_user"
            run.error = "原业务目标已失效，补偿动作等待独立审批"
            intent.update(state="waiting_approval", approval_step_id=step.step_id)
            run.add_event(
                "step.waiting_user",
                run.error,
                {
                    "step_id": step.step_id,
                    "node_id": step.node_id,
                    "tool_id": tool_id,
                    "action": action,
                    "source_step_id": source_step_id,
                    "intent_id": intent["intent_id"],
                },
            )
            return {
                "success": False,
                "outcome": "not_started",
                "error_code": "compensation_approval_required",
                "requires_approval": True,
                "compensation_step_id": step.step_id,
            }
        return {
            "success": False,
            "error_code": "compensation_approval_required",
            "message": "补偿动作需要单独授权；原业务结果保留，等待人工核对。",
            "reconciliation_required": True,
            **({"outcome": "not_started"} if source_step_id else {}),
        }
    budget = budget_exceeded_payload(
        run,
        additional_cost_units=orchestrator._step_cost_units(step),
        scope=f"{tool_id}.{action}",
    )
    if budget is not None:
        return {
            "success": False,
            "error_code": "budget_exceeded",
            **({"outcome": "not_started"} if source_step_id else {}),
        }
    previous = next((item for item in run.steps if item.node_id == step.node_id), None)
    if previous is not None and previous is not pending_undo:
        if source_step_id:
            return _verified_compensation_result(run, previous, context)
        return dict(previous.output or {"success": False, "error_code": "compensation_incomplete"})
    if previous is None:
        run.steps.append(step)
    original_status, original_error = run.status, run.error
    try:
        # Same billing, cancellation, deadline, idempotency and audit path as
        # ordinary steps, using a distinct deterministic execution identity.
        orchestrator._execute_step(run, step, runtime_context=context, node_outputs={})
        if source_step_id:
            return _verified_compensation_result(run, step, context)
        return dict(step.output or {"success": False, "error_code": "compensation_incomplete"})
    finally:
        run.status, run.error = original_status, original_error
        orchestrator._repo.save(run)


def _verified_compensation_result(
    run: AgentRun, step: Any, context: dict[str, Any]
) -> dict[str, Any]:
    """A sourced undo needs its original independent receipt, not its success flag."""
    import copy

    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        verified_effect_receipt,
        verify_step_result,
    )
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    identity = canonical_hash(
        {
            "run_id": run.run_id,
            "tool_id": step.tool_id,
            "action": step.action,
            "params": step.params,
            "source_step_id": step.depends_on[0] if len(step.depends_on) == 1 else "",
        }
    )
    if len(step.depends_on) != 1 or (step.node_id, step.step_id) != (
        f"compensation_{identity}",
        f"step_compensation_{identity}",
    ):
        return {
            "success": False,
            "outcome": "unknown",
            "reconciliation_required": True,
            "error_code": "compensation_identity_invalid",
        }

    denial = actor_tool_denial(step.tool_id, step.action, context, step.params)
    if denial is not None:
        return {**denial, "success": False, "outcome": "not_started"}
    call = latest_step_call(run, step)
    if (
        call is not None
        and call.metadata.get("verification_contract")
        and not verified_effect_receipt(run, step)
    ):
        verify_step_result(
            run=run, step=step, call=call, context={**context, **task_execution_context(run, step)}
        )
    if call is None or not verified_effect_receipt(run, step):
        return {
            "success": False,
            "outcome": "unknown",
            "reconciliation_required": True,
            "error_code": "compensation_verification_required",
            "compensation_step_id": step.step_id,
            "call_id": call.call_id if call else "",
        }
    return {
        **copy.deepcopy(call.output),
        "success": True,
        "outcome": "completed",
        "compensation_step_id": step.step_id,
        "call_id": call.call_id,
        "verification": copy.deepcopy(call.metadata["verification"]),
    }


def apply_failure_compensations(
    orchestrator: Any,
    run: AgentRun,
    *,
    plan: PlanGraph | None,
    runtime_context: dict[str, Any],
) -> None:
    if any(
        isinstance(record, dict) and record.get("status") == "invalid"
        for record in run.metadata.get("dependency_invalidations") or []
    ):
        from app.application.agent_orchestrator.dependency_recovery import (
            compensate_invalid_dependencies,
        )

        compensate_invalid_dependencies(orchestrator, run, runtime_context=runtime_context)
        return
    try:
        run_compensations(
            run,
            plan=plan,
            execute=lambda tool_id, action, params: execute_authorized_compensation(
                orchestrator, run, tool_id, action, params, runtime_context=runtime_context
            ),
            runtime_context=runtime_context,
            persist=orchestrator._repo.save,
        )
    except RECOVERABLE_ERRORS:
        logger.warning("失败补偿执行异常", exc_info=True)


__all__ = [
    "compensation_enabled",
    "run_compensations",
    "plan_parallel_enabled",
    "execute_authorized_compensation",
    "apply_failure_compensations",
]
