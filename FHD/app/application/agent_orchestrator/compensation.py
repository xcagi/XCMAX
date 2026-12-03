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
import logging
import os
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
from app.application.workflow.workflow_types import PlanGraph
from app.domain.task_lifecycle.failure_protocol import failure_details, recovery_decision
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
    from app.domain.autonomy.autonomy_guard import get_autonomy_guard

    spec = get_autonomy_guard().get_action_spec(tool_id, action) or {}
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
    persist: Callable[[AgentRun], Any] | None = None,
    affected_node_ids: set[str] | None = None,
    reconcile: Any | None = None,
) -> list[dict[str, Any]]:
    """按逆序补偿已完成的非幂等步骤；失败只记录，不改变原始失败结论。"""
    from app.application.agent_orchestrator.result_verification import verified_effect_receipt

    if not compensation_enabled(plan):
        return []
    legacy_done = set(run.metadata.get("compensated_node_ids") or [])
    history = list(run.metadata.get("compensation_results") or [])
    latest = {
        item["node_id"]: item for item in history if isinstance(item, dict) and "node_id" in item
    }
    unreviewed_done = set(legacy_done)
    done: list[str] = []
    executed: list[dict[str, Any]] = []
    blocked_dispatch = False
    for step in reversed(tuple(run.steps)):
        if affected_node_ids is not None and step.node_id not in affected_node_ids:
            continue
        if (
            step.status != "completed"
            or step.node_id.startswith("compensation_")
            or step.idempotent
        ):
            continue
        prior = latest.get(step.node_id) or {}
        receipt_step = _bound_compensation(
            run,
            prior.get("compensation_step_id"),
            prior.get("tool_id"),
            prior.get("action"),
            step.step_id,
        )
        if receipt_step is None and not prior:
            frozen, _ = _saved_compensation(run, step.step_id)
            if frozen is not None:
                receipt_step = _bound_compensation(
                    run, frozen.step_id, frozen.tool_id, frozen.action, step.step_id
                )
        record: dict[str, Any] = {
            "node_id": step.node_id,
            "step_id": step.step_id,
            "tool_id": prior.get("tool_id", step.tool_id),
            "action": prior.get("action", ""),
        }
        dispatched = False
        try:
            if receipt_step is not None:
                record.update(tool_id=receipt_step.tool_id, action=receipt_step.action)
                result = _compensation_result(run, receipt_step, runtime_context, refresh=True)
            elif prior and prior.get("outcome") != "not_started":
                # A lost receipt cannot turn a prior attempt into replay authority.
                if prior.get("success") is not True:
                    blocked_dispatch = True
                    continue
                result = _unverified_compensation()
            elif step.node_id in legacy_done and not prior:
                result = _unverified_compensation()
            elif (
                blocked_dispatch
                or not verified_effect_receipt(run, step)
                or _original_unsettled(run)
            ):
                result = {
                    "success": False,
                    "outcome": "not_started",
                    "error_code": "compensation_original_unsettled",
                    "retryable": False,
                }
            else:
                compensate = _spec_for(step.tool_id, step.action)
                if compensate is None or not compensate.get("action"):
                    continue
                tool_id = str(compensate.get("tool_id") or step.tool_id)
                action = str(compensate["action"])
                record.update(tool_id=tool_id, action=action)
                params = _compensation_params(compensate, dict(step.params or {}), step.output)
                params["_runtime_context"] = dict(runtime_context or {})
                dispatched = True
                result = execute(tool_id, action, params, step.step_id)
                if result.get("success") is True:
                    receipt_step = _bound_compensation(
                        run, result.get("compensation_step_id"), tool_id, action, step.step_id
                    )
                    if receipt_step is not None and receipt_step.params != {
                        key: value for key, value in params.items() if key != "_runtime_context"
                    }:
                        receipt_step = None
                    result = (
                        _compensation_result(run, receipt_step, runtime_context)
                        if receipt_step is not None
                        else _unverified_compensation()
                    )
        except WorkerLeaseLost:
            raise
        except RECOVERABLE_ERRORS as exc:
            logger.warning("补偿未完成 error_type=%s", type(exc).__name__)
            result = {
                "success": False,
                "error_code": "compensation_execution_failed"
                if dispatched
                else "compensation_contract_unavailable",
                **failure_details(exc, read_only=False, dispatched=dispatched),
            }
        record.update(
            success=result.get("success") is True,
            error_code=str(result.get("error_code") or ""),
            compensation_step_id=str(result.get("compensation_step_id") or ""),
            call_id=str(result.get("call_id") or ""),
            verification_status=str(
                (result.get("verification") or {}).get("status") or "not_verified"
            ),
            verification_report_sha256=str(
                (result.get("verification") or {}).get("report_sha256") or ""
            ),
            outcome_unknown=recovery_decision(result)["outcome"] == "unknown",
            **recovery_decision(result),
        )
        if record["success"]:
            done.append(step.node_id)
        else:
            blocked_dispatch = True
        unreviewed_done.discard(step.node_id)
        if record == prior:
            continue
        executed.append(record)
        history.append(record)
        run.add_event("compensation.executed", "执行失败补偿", record)
        # Rechecking one receipt must not erase another historical effect before
        # its own evidence is recorded, including a crash between these saves.
        run.metadata["compensated_node_ids"] = done + sorted(unreviewed_done)
        run.metadata["compensation_results"] = history
        if persist is not None:
            persist(run)
    run.metadata["compensated_node_ids"] = done + sorted(unreviewed_done)
    return executed


def _unverified_compensation() -> dict[str, Any]:
    return {
        "success": False,
        "outcome": "unknown",
        "error_code": "compensation_verification_required",
        "retryable": False,
        "independently_verified": False,
        "reconciliation_required": True,
    }


def _original_unsettled(run: AgentRun) -> bool:
    from app.application.agent_orchestrator.result_verification import verification_blocked

    receipts = [step.output for step in run.steps if step.output]
    settled_failure = any(
        output.get("success") is False
        and recovery_decision(output)["recovery_action"] in {"stop", "repair", "retry"}
        for output in receipts
    )
    return bool(
        run.status in {"unknown", "cancelled", "rejected", "timed_out"}
        or verification_blocked(run)
        or (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        or any(
            recovery_decision(output)["recovery_action"] in {"reconcile", "resume"}
            for output in receipts
        )
        or (run.metadata.get("non_retryable") and not settled_failure)
    )


def _bound_compensation(
    run: AgentRun, step_id: Any, tool_id: Any, action: Any, source_step_id: str = ""
) -> AgentStep | None:
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    for step in run.steps:
        if step.step_id == step_id and (step.tool_id, step.action) == (tool_id, action):
            original_identity = {
                "run_id": run.run_id,
                "tool_id": tool_id,
                "action": action,
                "params": step.params,
            }
            if step.depends_on:
                if len(step.depends_on) != 1 or (
                    source_step_id and step.depends_on != [source_step_id]
                ):
                    return None
                original_identity["source_step_id"] = step.depends_on[0]
            identity = canonical_hash(original_identity)
            if (step.node_id, step.step_id) == (
                f"compensation_{identity}",
                f"step_compensation_{identity}",
            ):
                return step
    return None


def _compensation_result(
    run: AgentRun, step: AgentStep, context: dict[str, Any], *, refresh: bool = False
) -> dict[str, Any]:
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        project_verification,
        verified_effect_receipt,
        verified_step_output,
        verify_step_result,
    )
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    denial = actor_tool_denial(step.tool_id, step.action, context, step.params)
    call = latest_step_call(run, step)
    if (
        refresh
        and denial is None
        and call is not None
        and call.metadata.get("verification_contract")
        and not verified_effect_receipt(run, step)
    ):
        # Only unsettled evidence needs another readback. Reissuing an accepted
        # report would change its hash and append duplicate compensation history.
        # Present authority is still checked above for every observation.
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
    result = verified_step_output(run, step)
    if not result or (result.get("success") is True and not verified_effect_receipt(run, step)):
        result = _unverified_compensation()
    if denial is not None:
        uncertain = recovery_decision(result)["recovery_action"] == "reconcile"
        result = {
            **denial,
            "success": False,
            "outcome": "unknown" if uncertain else "failed",
            "reconciliation_required": uncertain,
        }
    return {
        **result,
        "compensation_step_id": step.step_id,
        "retryable": False,
        "independently_verified": verified_effect_receipt(run, step),
        "call_id": call.call_id if call else "",
        "verification": copy.deepcopy(call.metadata.get("verification") or {}) if call else {},
    }


def plan_parallel_enabled() -> bool:
    """只读且幂等的独立节点允许同层并行；写节点仍由读写闸门与串行调度约束。"""
    raw = str(os.environ.get("XCAGI_PLAN_PARALLEL") or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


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
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import validate_tool_call
    from app.domain.task_lifecycle.budget import budget_exceeded_payload

    if run.status != "failed":
        return {
            "success": False,
            "error_code": "compensation_parent_not_failed",
            "retryable": False,
            "independently_verified": False,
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
            "independently_verified": False,
            "error_code": "compensation_receipt_missing",
            "compensation_step_id": saved_id,
        }
    if previous is not None:
        tool_id, action, params = previous.tool_id, previous.action, previous.params
    concrete = dict(params)
    concrete.pop("_runtime_context", None)
    original = next(
        (
            item
            for item in run.steps
            if (item.tool_id, item.action, item.params) == (tool_id, action, concrete)
            and item.node_id.startswith("compensation_")
            and (not source_step_id or not item.depends_on or item.depends_on == [source_step_id])
        ),
        None,
    )
    if original is not None:
        if _bound_compensation(run, original.step_id, tool_id, action, source_step_id) is None:
            return _unverified_compensation()
        result = _compensation_result(run, original, runtime_context, refresh=True)
        orchestrator._repo.save(run)
        return result
    validation = validate_tool_call(tool_id, action, concrete)
    if not validation.ok or validation.spec is None:
        return {
            "success": False,
            "error_code": "compensation_contract_invalid",
            "outcome": "not_started",
            "independently_verified": False,
        }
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
    if source_step_id:
        original_identity["source_step_id"] = source_step_id
    identity = canonical_hash(original_identity)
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
    previous = next((item for item in run.steps if item.node_id == step.node_id), None)
    if previous is not None:
        # The original evidence still checks present authority, without recharging.
        if previous.step_id != step.step_id or previous.params != concrete:
            return _unverified_compensation()
        result = _compensation_result(run, previous, context, refresh=True)
        orchestrator._repo.save(run)
        return result
    denial = actor_tool_denial(tool_id, spec.action, context, concrete)
    if denial is not None:
        return {**denial, "outcome": "not_started", "reconciliation_required": False}
    # The original step/plan's approval does not approve a compensating delete.
    # Never mint approval or call the unguarded business-dispatch facade here.
    from app.application.agent_orchestrator.run_repair import RunRepair

    if not RunRepair.can_auto_execute(step, context):
        return {
            "success": False,
            "error_code": "compensation_approval_required",
            "message": "补偿动作需要单独授权；原业务结果保留，等待人工核对。",
            "outcome": "not_started",
            "pending_approval": True,
            "reconciliation_required": False,
            "execution_state": "waiting_approval",
            "execution": {"outcome": "not_executed", "committed": False},
        }
    budget = budget_exceeded_payload(
        run,
        additional_cost_units=orchestrator._step_cost_units(step),
        scope=f"{tool_id}.{action}",
    )
    if budget is not None:
        return {"success": False, "error_code": "budget_exceeded", "outcome": "not_started"}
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
                    "contract_sha256": (call.metadata.get("verification_contract") or {}).get(
                        "contract_sha256"
                    ),
                    "output_sha256": call.metadata.get("verification_output_sha256"),
                }
                for call in run.tool_calls
            ],
        },
    )
    run.steps.append(step)
    # The tool admission verifies its step against the persisted plan revision;
    # publish the new compensation step before opening its effect.
    orchestrator._repo.save(run)
    original_status, original_error = run.status, run.error
    lost_parent = False
    try:
        # Same billing, cancellation, deadline, idempotency and audit path as
        # ordinary steps, using a distinct deterministic execution identity.
        orchestrator._execute_step(run, step, runtime_context=context, node_outputs={})
        return _compensation_result(run, step, context)
    except WorkerLeaseLost:
        lost_parent = True
        raise
    finally:
        if not lost_parent:
            run.status, run.error = original_status, original_error
            orchestrator._repo.save(run)


def apply_failure_compensations(
    orchestrator: Any,
    run: AgentRun,
    *,
    plan: PlanGraph | None,
    runtime_context: dict[str, Any],
    affected_node_ids: set[str] | None = None,
) -> None:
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
            reconcile=lambda tool_id, action, params: execute_authorized_compensation(
                orchestrator,
                run,
                tool_id,
                action,
                params,
                runtime_context=runtime_context,
                reconcile_only=True,
            ),
            runtime_context=runtime_context,
            persist=orchestrator._repo.save,
            affected_node_ids=affected_node_ids,
        )
    except WorkerLeaseLost:
        raise
    except RECOVERABLE_ERRORS as exc:
        run.metadata["compensation_failure"] = failure_details(exc, read_only=False, uncertain=True)
        logger.warning("失败补偿未完成 error_type=%s", type(exc).__name__)


__all__ = [
    "compensation_enabled",
    "run_compensations",
    "plan_parallel_enabled",
    "execute_authorized_compensation",
    "apply_failure_compensations",
]
