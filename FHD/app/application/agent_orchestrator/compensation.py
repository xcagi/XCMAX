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

import copy
import inspect
import logging
import os
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from app.application.agent_orchestrator.result_verification import (
    latest_step_call,
    pending_execution_receipt,
    project_verification,
    verified_step_output,
    verify_step_result,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.task_background import task_execution_context
from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
from app.application.workflow.workflow_types import PlanGraph
from app.domain.task_lifecycle.results import (
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_requires_reconciliation,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

ExecuteFn = Callable[[str, str, dict[str, Any], str], dict[str, Any]]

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
    affected_node_ids: set[str] | None = None,
    reconcile: ExecuteFn | None = None,
) -> list[dict[str, Any]]:
    """按逆序补偿已完成的非幂等步骤；失败只记录，不改变原始失败结论。"""
    if not compensation_enabled(plan):
        return []
    done = list(run.metadata.get("compensated_node_ids") or [])
    pending = list(run.metadata.get("compensation_pending_node_ids") or [])
    executed: list[dict[str, Any]] = []
    history = list(run.metadata.get("compensation_results") or [])
    for step in reversed(tuple(run.steps)):
        if affected_node_ids is not None and step.node_id not in affected_node_ids:
            continue
        if (
            step.status != "completed"
            or step.node_id in done
            or step.node_id.startswith("compensation_")
        ):
            continue
        rechecking = step.node_id in pending
        if rechecking and reconcile is None:
            continue
        if step.idempotent:
            continue
        prior: dict[str, Any] = next(
            (row for row in reversed(history) if row.get("node_id") == step.node_id), {}
        )
        if prior.get("outcome_unknown") and not prior.get("compensation_step_id"):
            # Without an original call identity there is no safe replay or lookup.
            continue
        frozen, frozen_id = _saved_compensation(run, step.step_id)
        if frozen is not None:
            tool_id, action, params = frozen.tool_id, frozen.action, dict(frozen.params)
        elif frozen_id:
            tool_id, action, params = (
                str(prior.get("tool_id") or ""),
                str(prior.get("action") or ""),
                {},
            )
        else:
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
        try:
            # A pending undo may only read its original receipt. The execution
            # callback is never reused to guess whether the first undo happened.
            handler = reconcile if rechecking else execute
            assert handler is not None
            result = _invoke_compensation_handler(handler, tool_id, action, params, step.step_id)
            record["execution_succeeded"] = (result or {}).get("success") is True
            record["success"] = bool(
                record["execution_succeeded"]
                and (result or {}).get("independently_verified") is True
                and not execution_result_error(result)
                and not execution_result_requires_reconciliation(result)
                and not pending_execution_receipt(result)
            )
            record["compensation_step_id"] = str((result or {}).get("compensation_step_id") or "")
            record["call_id"] = str((result or {}).get("call_id") or "")
            report = (result or {}).get("verification") or {}
            record["verification_status"] = str(report.get("status") or "not_verified")
            record["verification_report_sha256"] = str(report.get("report_sha256") or "")
            record["error_code"] = str((result or {}).get("error_code") or "")
            record["reconciliation_required"] = execution_result_requires_reconciliation(result)
            record["outcome_unknown"] = execution_result_outcome_unknown(
                result
            ) or pending_execution_receipt(result)
            record["message"] = str((result or {}).get("message") or "")[:200]
        except RECOVERABLE_ERRORS as exc:
            logger.warning("补偿执行失败：%s.%s %s", tool_id, action, exc)
            record.update(
                success=False,
                error_code="compensation_outcome_unknown",
                reconciliation_required=True,
                outcome_unknown=True,
                message=f"补偿执行失败：{exc}",
            )
        executed.append(record)
        if record["success"]:
            done.append(step.node_id)
            if rechecking:
                pending.remove(step.node_id)
        elif not rechecking and record.get("error_code") != "compensation_approval_required":
            pending.append(step.node_id)
        run.add_event("compensation.executed", "执行失败补偿", record)
    if executed:
        run.metadata["compensated_node_ids"] = done
        run.metadata["compensation_pending_node_ids"] = pending
        run.metadata["compensation_results"] = history + executed
    return executed


def plan_parallel_enabled() -> bool:
    """只读且幂等的独立节点允许同层并行；写节点仍由读写闸门与串行调度约束。"""
    raw = str(os.environ.get("XCAGI_PLAN_PARALLEL") or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _invoke_compensation_handler(
    handler: ExecuteFn,
    tool_id: str,
    action: str,
    params: dict[str, Any],
    source_step_id: str,
) -> dict[str, Any]:
    """Support both 3-arg legacy callbacks and 4-arg source-step-aware callbacks."""
    sig = inspect.signature(handler)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs or len(positional) >= 4:
        return handler(tool_id, action, params, source_step_id)
    return handler(tool_id, action, params)


def _saved_compensation(run: AgentRun, source_step_id: str) -> tuple[AgentStep | None, str]:
    """Find the original undo even when the registry or its parameters changed."""
    if not source_step_id:
        return None, ""
    saved_id = next(
        (
            str(row["compensation_step_id"])
            for row in reversed(run.metadata.get("compensation_results") or [])
            if row.get("step_id") == source_step_id and row.get("compensation_step_id")
        ),
        "",
    )
    matches = [
        step
        for step in run.steps
        if step.node_id.startswith("compensation_")
        and (step.step_id == saved_id if saved_id else step.depends_on == [source_step_id])
    ]
    if len(matches) == 1:
        return matches[0], matches[0].step_id
    return None, saved_id or ("ambiguous_original_compensation" if matches else "")


def registered_compensation_steps(run: AgentRun) -> list[Any]:
    """Identify only host-admitted undo steps, never a model-chosen node prefix."""
    admissions = [
        event.data
        for event in getattr(run, "events", ())
        if event.event_type == "compensation.admitted"
    ]
    if not admissions:
        return []
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.result_verification import _binding_valid, _scope

    planned = {node.get("node_id") for node in (run.metadata.get("plan") or {}).get("nodes", [])}
    steps = {step.step_id: step for step in run.steps}
    calls = {call.call_id: call for call in run.tool_calls}
    context = run.metadata.get("runtime_context") or {}
    result = []
    for step in run.steps:
        if step.node_id in planned:
            continue
        records = [
            admission for admission in admissions if admission.get("step_id") == step.step_id
        ]
        if len(records) != 1:
            continue
        admission = records[0]
        identity = canonical_hash(
            {
                "run_id": run.run_id,
                "tool_id": step.tool_id,
                "action": step.action,
                "params": step.params,
            }
        )
        if (
            (step.step_id, step.node_id)
            != (f"step_compensation_{identity}", f"compensation_{identity}")
            or admission.get("scope") != _scope(run, context)
            or admission.get("input_sha256") != canonical_hash(step.params)
            or admission.get("risk") != step.risk
            or admission.get("idempotent") is not step.idempotent
            or not admission.get("source_calls")
        ):
            continue
        try:
            sources_match = True
            for source in admission["source_calls"]:
                call = calls[source["call_id"]]
                original = replace(steps[call.step_id], params=call.params, output=call.output)
                contract = call.metadata.get("verification_contract")
                if source != {
                    "call_id": call.call_id,
                    "contract_sha256": (contract or {}).get("contract_sha256"),
                    "output_sha256": call.metadata.get("verification_output_sha256"),
                } or not _binding_valid(run, original, call, context, contract):
                    sources_match = False
                    break
            bound_calls = [call for call in run.tool_calls if call.step_id == step.step_id]
            for call in bound_calls:
                contract = call.metadata.get("verification_contract") or {}
                if (
                    {
                        key: contract.get(key)
                        for key in ("tool_version", "read_only", "output_schema")
                    }
                    != admission.get("execution_contract")
                    or contract.get("contract_sha256")
                    != canonical_hash(
                        {key: value for key, value in contract.items() if key != "contract_sha256"}
                    )
                    or contract.get("scope") != admission["scope"]
                    or (contract.get("step_id"), contract.get("node_id"), contract.get("call_id"))
                    != (step.step_id, step.node_id, call.call_id)
                    or (call.tool_id, call.action, call.params)
                    != (step.tool_id, step.action, step.params)
                    or contract.get("input_sha256") != admission["input_sha256"]
                ):
                    sources_match = False
                    break
            if sources_match:
                result.append(step)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return result


def execute_authorized_compensation(
    orchestrator: Any,
    run: AgentRun,
    tool_id: str,
    action: str,
    params: dict[str, Any],
    *,
    runtime_context: dict[str, Any],
    source_step_id: str = "",
    reconcile_only: bool = False,
) -> dict[str, Any]:
    """Undo is a new action, not authority inherited from an approved create."""
    from app.application.agent_orchestrator.budget import budget_exceeded_payload
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import validate_tool_call

    if run.status != "failed":
        return {
            "success": False,
            "error_code": "compensation_parent_not_failed",
            "retryable": False,
            "execution": {"outcome": "not_executed", "committed": False},
        }
    parent = orchestrator._repo.get(run.run_id)
    if parent is None:
        raise WorkerLeaseLost("original task missing before compensation")
    if parent.status == "failed" and parent.error != run.error:
        run.__dict__.update(copy.deepcopy(parent.__dict__))
        raise WorkerLeaseLost("original task changed before compensation")
    # Publish the workflow failure before normal tool checkpoints. The original
    # snapshot CAS and worker lease remain authoritative; compensation cannot
    # create a parent, replace a newer failure, or reopen another terminal state.
    if not orchestrator._repo.save_if_unchanged(run, parent):
        current = orchestrator._repo.get(run.run_id) or parent
        run.__dict__.update(copy.deepcopy(current.__dict__))
        raise WorkerLeaseLost("original task changed before compensation")
    original_status, original_error = run.status, run.error

    previous, saved_id = _saved_compensation(run, source_step_id)
    if saved_id and previous is None:
        return {
            "success": False,
            "outcome": "unknown",
            "reconciliation_required": True,
            "error_code": "compensation_receipt_missing",
            "compensation_step_id": saved_id,
        }
    if previous is not None:
        tool_id, action, params = previous.tool_id, previous.action, previous.params
    concrete = dict(params)
    concrete.pop("_runtime_context", None)
    validation = validate_tool_call(tool_id, action, concrete)
    if not validation.ok or validation.spec is None:
        return {"success": False, "error_code": "compensation_contract_invalid"}
    spec = validation.spec
    context = dict(runtime_context)
    denial = actor_tool_denial(tool_id, spec.action, context, concrete)
    if denial is not None:
        return denial
    if "_actor_authorization" in context:
        from app.application.capability_catalog import authorized_tool_specs

        scoped = authorized_tool_specs(
            context, include_aiopen=True, specs={(tool_id, spec.action): spec}
        )
        scoped_spec = scoped.get((tool_id, spec.action))
        if scoped_spec is None:
            return {"success": False, "error_code": "compensation_contract_invalid"}
        spec = scoped_spec
    context["tool_schema_digest"] = spec.schema_digest
    original_identity = {
        "run_id": run.run_id,
        "tool_id": tool_id,
        "action": spec.action,
        "params": concrete,
    }
    legacy_identity = canonical_hash(original_identity)
    identity = (
        canonical_hash({**original_identity, "source_step_id": source_step_id})
        if source_step_id
        else legacy_identity
    )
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
    # The original step/plan's approval does not approve a compensating delete.
    # Never mint approval or call the unguarded business-dispatch facade here.
    from app.application.agent_orchestrator.run_repair import RunRepair

    if not RunRepair.can_auto_execute(step, context):
        return {
            "success": False,
            "error_code": "compensation_approval_required",
            "message": "补偿动作需要单独授权；原业务结果保留，等待人工核对。",
            "reconciliation_required": False,
            "execution_state": "waiting_approval",
            "pending_approval": True,
            "execution": {"outcome": "not_executed", "committed": False},
        }
    if previous is None:
        previous = next((item for item in run.steps if item.node_id == step.node_id), None)
    if previous is None and source_step_id:
        # Old records lack the source-step component. Observe them conservatively;
        # changing the identity scheme must never replay a historical undo.
        previous = next(
            (item for item in run.steps if item.node_id == f"compensation_{legacy_identity}"), None
        )
    if previous is None and reconcile_only:
        return {
            "success": False,
            "reconciliation_required": True,
            "error_code": "compensation_original_receipt_missing",
        }
    lost_parent = False
    try:
        if previous is not None:
            step = previous
            call = latest_step_call(run, step)
            if call is not None and call.metadata.get("verification_contract"):
                verify_step_result(
                    run=run,
                    step=step,
                    call=call,
                    context={
                        **context,
                        "run_id": run.run_id,
                        "step_id": step.step_id,
                        "node_id": step.node_id,
                        **task_execution_context(run, step),
                    },
                )
                project_verification(run)
        else:
            budget = budget_exceeded_payload(
                run,
                additional_cost_units=orchestrator._step_cost_units(step),
                scope=f"{tool_id}.{action}",
            )
            if budget is not None:
                return {"success": False, "error_code": "budget_exceeded"}
            from app.application.agent_orchestrator.result_verification import _scope

            run.add_event(
                "compensation.admitted",
                "宿主登记独立授权的补偿步骤",
                {
                    "step_id": step.step_id,
                    "scope": _scope(run, context),
                    "input_sha256": canonical_hash(concrete),
                    "risk": step.risk,
                    "idempotent": step.idempotent,
                    "schema_digest": spec.schema_digest,
                    "execution_contract": {
                        "tool_version": str(spec.version),
                        "read_only": bool(spec.is_read_only_call(concrete)),
                        "output_schema": copy.deepcopy(spec.output_schema),
                    },
                    "source_calls": [
                        {
                            "call_id": call.call_id,
                            "contract_sha256": (
                                call.metadata.get("verification_contract") or {}
                            ).get("contract_sha256"),
                            "output_sha256": call.metadata.get("verification_output_sha256"),
                        }
                        for call in run.tool_calls
                    ],
                },
            )
            run.steps.append(step)
            orchestrator._repo.save(run)
            # Use the normal authorized execution and durable receipt boundary.
            orchestrator._execute_step(run, step, runtime_context=context, node_outputs={})
        return _compensation_result(run, step)
    except WorkerLeaseLost:
        lost_parent = True
        raise
    finally:
        if not lost_parent:
            run.status, run.error = original_status, original_error
            orchestrator._repo.save(run)


def _compensation_result(run: AgentRun, step: AgentStep) -> dict[str, Any]:
    """Execution success cannot substitute for the original independent report."""
    call = latest_step_call(run, step)
    result = verified_step_output(run, step)
    if not result or (
        result.get("success") is True
        and (call is None or not call.metadata.get("verification_contract"))
    ):
        result.update(
            success=False,
            outcome="unknown",
            retryable=False,
            reconciliation_required=True,
            error_code="compensation_verification_required",
        )
    result["independently_verified"] = bool(result.get("success") is True)
    result["compensation_step_id"] = step.step_id
    result["call_id"] = call.call_id if call else ""
    result["verification"] = copy.deepcopy(call.metadata.get("verification") or {}) if call else {}
    return result


def apply_failure_compensations(
    orchestrator: Any,
    run: AgentRun,
    *,
    plan: PlanGraph | None,
    runtime_context: dict[str, Any],
    affected_node_ids: set[str] | None = None,
) -> None:
    lost_parent = False
    try:
        run_compensations(
            run,
            plan=plan,
            execute=lambda tool_id, action, params, source_step_id: execute_authorized_compensation(
                orchestrator,
                run,
                tool_id,
                action,
                params,
                runtime_context=runtime_context,
                source_step_id=source_step_id,
            ),
            reconcile=lambda tool_id, action, params, source_step_id="": (
                execute_authorized_compensation(
                    orchestrator,
                    run,
                    tool_id,
                    action,
                    params,
                    runtime_context=runtime_context,
                    source_step_id=source_step_id,
                    reconcile_only=True,
                )
            ),
            runtime_context=runtime_context,
            affected_node_ids=affected_node_ids,
        )
    except WorkerLeaseLost:
        lost_parent = True
        raise
    except RECOVERABLE_ERRORS:
        logger.warning("失败补偿执行异常", exc_info=True)
    finally:
        if not lost_parent:
            orchestrator._repo.save(run)


__all__ = [
    "compensation_enabled",
    "run_compensations",
    "plan_parallel_enabled",
    "execute_authorized_compensation",
    "apply_failure_compensations",
]
