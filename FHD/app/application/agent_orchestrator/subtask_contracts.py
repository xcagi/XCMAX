"""Child contracts at the existing AgentRun boundary, without an execution loop.

The model proposes work. Host identity, ToolSpec, the original parent goal and
SQL admission supply its executable boundary. This module grants no authority.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

from app.application.agent_orchestrator.task_context import (
    apply_task_context,
    build_task_context,
    task_context_of,
)
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_answers,
    goal_scope,
    validate_goal_contract,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.budget import apply_ai_budget_metadata, extract_ai_cost_budget_units
from app.domain.task_lifecycle.subtask_contract import (
    SubtaskContract,
    SubtaskContractError,
    freeze_contract,
    validate_contract,
    validate_contract_input,
)

CONTRACT_KEY = "subtask_contract"


def _workspace(run: Any) -> dict[str, str]:
    context = run.metadata.get("runtime_context") or {}
    normalized = build_task_context(run, context)
    return {
        "workspace_id": str(normalized.get("workspace_id") or normalized["task_id"]),
        "path": str(normalized.get("workspace_path") or context.get("workspace_root") or ""),
        "isolation": str(normalized.get("isolation") or "business_workspace"),
    }


def parent_goal_digest(parent: Any) -> str:
    original = parent.metadata.get("runtime_goal_contract")
    goal = validate_goal_contract(original) if original else build_goal_contract(parent)
    # A frozen goal is not a seal over an arbitrary replacement run message.
    if goal["request"]["text"] != parent.message:
        raise SubtaskContractError("parent_goal_changed", "父任务原始目标已改变")
    answers = goal_answers(parent)
    return (
        canonical_digest({"goal": goal["digest"], "answers": answers})
        if answers
        else goal["digest"]
    )


def contract_allowed_actions(run: Any, proposed: list[str] | None) -> list[str] | None:
    """Restore a current employee catalogue inside the frozen original ceiling."""
    saved = run.metadata.get(CONTRACT_KEY)
    if saved is None:
        return proposed
    contract = validate_contract(saved)
    allowed = set(contract.allowed_actions)
    if proposed is not None and not allowed <= set(proposed):
        raise SubtaskContractError("subtask_capability_missing", "原子任务所需能力已不可用")
    if not set(contract.required_capabilities) <= allowed:
        raise SubtaskContractError("subtask_capability_missing", "原合同所需能力不在冻结权限内")
    return sorted(allowed)


def _scope(run: Any) -> tuple[str, str, str]:
    return str(run.user_id), tenant_id_of_run(run), mod_id_of_run(run)


def _parent(run: Any, read_run: Callable[[str], Any]) -> Any:
    context = run.metadata.get("runtime_context") or {}
    parent = read_run(str(context.get("parent_run_id") or ""))
    if (
        parent is None
        or parent.run_id == run.run_id
        or _scope(parent) != _scope(run)
        or not all(_scope(run)[:2])
    ):
        raise SubtaskContractError("subtask_parent_unavailable", "子任务缺少同一授权范围的原父任务")
    return parent


def _plan_input(run: Any) -> dict[str, Any]:
    if run.metadata.get("runtime_type") == "xiaox":
        return {
            "objective": run.message,
            "input": copy.deepcopy(run.metadata.get("_xiaox_input_data")),
        }
    revision = run.metadata.get("plan_revision") or {}
    history = revision.get("history") or []
    plan = (history[0].get("plan") if history else None) or run.metadata.get("plan") or {}
    return {
        "plan_id": plan.get("plan_id"),
        "nodes": copy.deepcopy(plan.get("nodes") or []),
        "assignments": copy.deepcopy(
            (plan.get("metadata") or {}).get("assignment_contracts") or {}
        ),
    }


def _without_execution_annotations(payload: Any) -> Any:
    """Drop execution-time annotations the runtime adds after the contract froze."""
    if not isinstance(payload, dict) or not isinstance(payload.get("nodes"), list):
        return payload
    cleaned = copy.deepcopy(payload)
    for node in cleaned["nodes"]:
        if isinstance(node, dict):
            # 风险与幂等由服务端工具策略在审计后复核，不属于冻结输入。
            node.pop("idempotent", None)
            node.pop("risk", None)
    return cleaned


def _input_matches(run: Any, contract: SubtaskContract) -> bool:
    current = _without_execution_annotations(_plan_input(run))
    contract_input = _without_execution_annotations(contract.input_data)
    if current == contract_input:
        return True
    if run.metadata.get("runtime_type") == "xiaox" or not isinstance(contract_input, dict):
        return False
    from app.application.agent_orchestrator.param_references import (
        host_reference_params,
        resolve_references,
    )
    from app.application.agent_orchestrator.result_verification import verified_step_output
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    original = copy.deepcopy(contract_input)
    outputs = {
        step.node_id: verified_step_output(run, step)
        for step in run.steps
        if step.status == "completed"
    }
    nodes = current.get("nodes") or []
    if len(nodes) != len(original.get("nodes") or []):
        return False
    for expected, actual in zip(original["nodes"], nodes, strict=True):
        if expected.get("params") == actual.get("params"):
            continue
        spec = get_tool_action_spec(expected["tool_id"], expected["action"])
        raw, deferred = host_reference_params(
            expected["tool_id"], expected["action"], expected["params"]
        )
        errors: list[str] = []
        resolved = resolve_references(raw, outputs, errors, spec.input_schema if spec else None)
        if errors:
            return False
        for path, value in deferred:
            target = resolved
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
        expected["params"] = resolved
    return bool(original == current)


def _actions_and_output(run: Any) -> tuple[list[str], dict[str, Any]]:
    from app.application.agent_orchestrator.tool_spec import (
        build_tool_specs_v2,
        get_tool_action_spec,
    )

    if run.metadata.get("runtime_type") == "xiaox":
        actions = run.metadata.get("runtime_allowed_actions")
        if actions is None:
            # Catalogue discovery never replaces the current actor/pack/Mod gate.
            actions = [f"{tool}.{action}" for tool, action in build_tool_specs_v2()]
        return sorted(set(actions)), {
            "type": "object",
            "required": ["xiaox_result"],
            "properties": {
                "xiaox_result": {
                    "type": "object",
                    "required": ["ok", "output"],
                    "properties": {"ok": {"const": True}, "output": {"type": "string"}},
                }
            },
        }
    from app.application.agent_orchestrator.run_models import active_plan_steps

    actions = []
    properties = {}
    # Superseded nodes stay on the ledger; the output contract follows the active graph.
    for step in active_plan_steps(run):
        if step.status == "skipped":
            continue
        if (step.tool_id, step.action) == ("clarify", "ask"):
            # Existing host control nodes never enter AgentToolExecutor.
            # Their original owner answer is independently checked by the
            # clarification control receipt, rather than a fictitious ToolSpec.
            properties[step.node_id] = {
                "type": "object",
                "required": ["answer_confirmed"],
                "properties": {"answer_confirmed": {"const": True}},
            }
            continue
        spec = get_tool_action_spec(step.tool_id, step.action)
        if spec is None:
            raise SubtaskContractError("subtask_capability_missing", "子任务工具能力未登记")
        actions.append(f"{step.tool_id}.{step.action}")
        properties[step.node_id] = copy.deepcopy(spec.output_schema)
    return sorted(set(actions)), {
        "type": "object",
        "required": ["node_outputs"],
        "properties": {
            "node_outputs": {
                "type": "object",
                "required": list(properties),
                "properties": properties,
                "additionalProperties": False,
            }
        },
    }


def _delegated_recovery_reads(parent: Any, run: Any, task_id: str) -> set[str]:
    """Use the parent's original delegated read scope for an issued action."""
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    context = run.metadata.get("runtime_context") or {}
    goal_node_id = context.get("goal_node_id")
    if len(run.steps) != 1 or context.get("source") != "xiaox_runtime" or not goal_node_id:
        return set()
    step = run.steps[0]
    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    for call in calls.values():
        if (
            call.get("child_task_id") != task_id
            or call.get("goal_node_id") != goal_node_id
            or (call.get("tool_id"), call.get("action"), call.get("params"))
            != (step.tool_id, step.action, step.params)
        ):
            continue
        return {
            action
            for action in call.get("narrowed_allowed_actions") or []
            if (spec := get_tool_action_spec(*action.split(".", 1))) is not None
            and spec.read_only
            and spec.idempotent
            and spec.risk == "low"
        }
    return set()


def _parent_deadline(parent: Any) -> str | None:
    contract = parent.metadata.get(CONTRACT_KEY)
    if contract:
        return validate_contract(contract).deadline
    metadata = parent.metadata.get("xiaox_runtime") or {}
    value = metadata.get("execution_deadline_at", metadata.get("deadline_at"))
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return datetime.fromtimestamp(value, UTC).isoformat()
    return None


def unaccounted_child_budget(parent: Any, read_run: Callable[[str], Any]) -> int:
    """Project child commitments not already present in the original budget ledger.

    Native receipts settle child cost into the parent's used/reserved counters.
    Their aliases must never charge it twice. Other children keep their original
    envelope until an independently known terminal outcome releases it.
    """
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation

    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    total = 0
    for child_id in parent.metadata.get("child_results") or {}:
        child = read_run(child_id)
        if child is None or not child.metadata.get(CONTRACT_KEY):
            raise SubtaskContractError("subtask_budget_unknown", "原子任务预算缺少可核对回执")
        contract = validate_contract(child.metadata[CONTRACT_KEY])
        spent = int(child.metadata.get("ai_cost_units_total") or 0)
        if child.status in {"completed", "cancelled", "rejected", "failed"} and not (
            requires_retry_reconciliation(child)
        ):
            obligation = spent
        elif contract.budget.cost_units is None:
            raise SubtaskContractError("subtask_budget_unknown", "在途子任务没有明确预算上限")
        else:
            obligation = max(spent, contract.budget.cost_units)
        matching = [row for row in calls.values() if row.get("child_task_id") == contract.task_id]
        accounted = max((int(row.get("accounted_cost_units") or 0) for row in matching), default=0)
        reserved = max((int(row.get("reservation_units") or 0) for row in matching), default=0)
        total += max(0, obligation - accounted - reserved)
    return total


def validate_run_contract_output(run: Any, output: Any | None = None) -> None:
    """Validate the original frozen contract against the active graph's official schema."""
    from app.domain.task_lifecycle.subtask_contract import validate_contract_output

    contract = run.metadata.get(CONTRACT_KEY)
    if not contract:
        raise SubtaskContractError("contract_missing", "原子任务缺少冻结合同")
    output_schema = None
    if (run.metadata.get("plan_revision") or {}).get("version"):
        _, output_schema = _actions_and_output(run)
    validate_contract_output(
        contract,
        run.final_output if output is None else output,
        output_schema=output_schema,
    )


def _bind_first_child_goal_scope(run: Any, context: dict[str, Any]) -> None:
    """Complete host-derived identities before the initial SQL child admission."""
    goal = run.metadata.get("runtime_goal_contract")
    if goal is None:
        return
    original = run.metadata.get("runtime_context") or {}
    missing = {
        key: context[key] for key in ("parent_task_id", "root_run_id") if original.get(key) is None
    }
    if not missing:
        return
    digest = validate_runtime_goal(run)
    if run.metadata.get("runtime_goal_digest") != digest:
        raise SubtaskContractError("subtask_goal_scope_changed", "原目标合同摘要不一致")
    if (
        run.events
        or run.tool_calls
        or run.llm_calls
        or run.retrieval_calls
        or run.artifacts
        or run.final_output
        or run.metadata.get("xiaox_runtime")
        or "obligations" in goal
    ):
        raise SubtaskContractError(
            "subtask_goal_scope_changed", "已有原目标证据，不能补写子任务身份"
        )
    updated = {key: copy.deepcopy(value) for key, value in goal.items() if key != "digest"}
    updated["scope"].update(missing)
    # The new scope may contain only the missing host identities.
    admitted = copy.copy(run)
    admitted.metadata = {**run.metadata, "runtime_context": context}
    if updated["scope"] != goal_scope(admitted):
        raise SubtaskContractError("subtask_goal_scope_changed", "子任务原有授权范围不能改变")
    digest = canonical_digest(updated)
    run.metadata.update(
        runtime_goal_contract={**updated, "digest": digest}, runtime_goal_digest=digest
    )


def prepare_subtask_contract(
    run: Any, read_run: Callable[[str], Any], *, initial_admission: bool = False
) -> dict[str, Any] | None:
    """Pure preparation; no parent mutation, budget debit, worker or file creation."""
    context = run.metadata.get("runtime_context") or {}
    if not context.get("parent_run_id"):
        if run.metadata.get(CONTRACT_KEY):
            raise SubtaskContractError("subtask_parent_missing", "合同必须绑定原父任务")
        return None
    parent = _parent(run, read_run)
    if run.metadata.get(CONTRACT_KEY):
        validate_subtask_binding(run, parent)
        return cast("dict[str, Any]", run.metadata[CONTRACT_KEY])
    parent_task = task_context_of(parent)
    declared = context.get("parent_task_id")
    if declared and str(declared) != parent_task["task_id"]:
        raise SubtaskContractError("subtask_parent_changed", "子任务声明的父任务身份不一致")
    root = str(parent_task.get("root_run_id") or parent.run_id)
    if context.get("root_run_id") and str(context["root_run_id"]) != root:
        raise SubtaskContractError("subtask_root_changed", "子任务根身份与原父任务不一致")
    plan_meta = (run.metadata.get("plan") or {}).get("metadata") or {}
    handoff = (
        bool(plan_meta.get("handoff_request"))
        and run.plan_id == f"handoff-{parent_task['task_id']}"
    )
    task_id = str(context.get("task_id") or task_context_of(run).get("task_id") or run.run_id)
    assignments = ((parent.metadata.get("plan") or {}).get("metadata") or {}).get(
        "assignment_contracts"
    ) or {}
    assignment = assignments.get(str(context.get("node_id") or "")) or {}
    continuation = (
        not handoff
        and not assignment
        and task_id == parent_task["task_id"]
        and task_context_of(run)["attempt"] > parent_task["attempt"]
    )
    if continuation and (
        task_context_of(run)["attempt"] != parent_task["attempt"] + 1
        or parent.status not in {"completed", "failed", "blocked"}
    ):
        raise SubtaskContractError(
            "subtask_continuation_invalid", "续办必须接续原任务已停止的准确下一次尝试"
        )
    if assignment:
        if (
            assignment.get("employee_id") != context.get("employee_id")
            or assignment.get("objective") != run.message
        ):
            raise SubtaskContractError("subtask_assignment_changed", "员工执行与冻结派工提案不一致")
        task_id = assignment["task_id"]
    if task_id == parent_task["task_id"] and not (handoff or continuation):
        task_id = "task_" + canonical_digest([parent.run_id, run.run_id])[:40]
    context = copy.deepcopy(context)
    context.update(task_id=task_id, parent_task_id=parent_task["task_id"], root_run_id=root)
    if initial_admission:
        _bind_first_child_goal_scope(run, context)
    run.metadata["runtime_context"] = context
    apply_task_context(run, context)
    actions, output_schema = _actions_and_output(run)
    original_actions = actions
    if not assignment:
        actions = sorted(set(actions) | _delegated_recovery_reads(parent, run, task_id))
    required = assignment.get("required_capabilities") or []
    if (
        assignment
        and run.metadata.get("runtime_type") == "xiaox"
        and (
            not isinstance(run.metadata.get("runtime_allowed_actions"), list)
            or run.metadata.get("runtime_employee_catalogue_bound") is False
        )
    ):
        raise SubtaskContractError(
            "subtask_capabilities_unbound", "派工必须具有所选员工当前已核定的工具范围"
        )
    if not isinstance(required, list) or any(
        not isinstance(capability, str) or capability not in actions for capability in required
    ):
        raise SubtaskContractError(
            "subtask_capability_missing", "所选员工当前工具范围不满足任务所需能力"
        )
    required = sorted(set(required))
    if required and run.metadata.get("runtime_type") == "xiaox":
        # Model proposals may narrow the employee's original gate, never grant
        # another capability. Keep the original pack scope for exact restore;
        # every generation's grant is bounded by these frozen contract actions.
        actions = required
    from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2

    forbidden = sorted(
        {f"{tool}.{action}" for tool, action in build_tool_specs_v2()} - set(actions)
    )
    payload = _plan_input(run)
    budget = extract_ai_cost_budget_units(run.metadata, context)
    parent_budget = extract_ai_cost_budget_units(
        parent.metadata, parent.metadata.get("runtime_context")
    )
    if parent_budget is not None:
        if budget is not None and budget > parent_budget:
            raise SubtaskContractError("subtask_budget_exceeded", "子任务预算不能超过父任务")
        budget = parent_budget if budget is None else budget
        # Native claims already reserve their envelope. Other admissions may
        # tighten the inherited cap to the currently unallocated parent credit.
        calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
        matching = [row for row in calls.values() if row.get("child_task_id") == task_id]
        if not matching:
            allocated = (
                int(parent.metadata.get("ai_cost_units_total") or 0)
                + int(parent.metadata.get("reserved_cost_units") or 0)
                + unaccounted_child_budget(parent, read_run)
            )
            budget = min(budget, max(0, parent_budget - allocated))
        apply_ai_budget_metadata(run, {"ai_cost_budget_units": budget})
        context["ai_cost_budget_units"] = budget
    goal_digest = parent_goal_digest(parent)
    frozen = freeze_contract(
        {
            "relation": "handoff" if handoff else "continuation" if continuation else "subtask",
            "task_id": task_id,
            "run_id": run.run_id,
            "parent_task_id": parent_task["task_id"],
            "parent_run_id": parent.run_id,
            "root_run_id": root,
            "owner_id": run.user_id,
            "tenant_id": tenant_id_of_run(run),
            "mod_id": mod_id_of_run(run),
            "employee_id": str(context.get("employee_id") or ""),
            "objective": run.message,
            "parent_goal_digest": goal_digest,
            "acceptance_conditions": assignment.get("acceptance_conditions")
            or ["输出符合冻结 Schema", "原始业务或模型回执通过现有独立核验"],
            "in_scope": assignment.get("in_scope")
            or ["在原父目标及当前身份、工作区与冻结工具授权范围内完成本任务"],
            "out_of_scope": assignment.get("out_of_scope")
            or ["父任务未授权的目标、账号、租户、Mod、工具及工作区"],
            "input_data": payload,
            "input_schema": {"type": "object"},
            "input_sources": [
                {"kind": "parent_goal", "ref": parent.run_id, "digest": goal_digest},
                {"kind": "host_context", "ref": run.run_id, "digest": canonical_digest(payload)},
            ],
            "output_schema": output_schema,
            "delivery_schema": copy.deepcopy(assignment.get("output_schema") or {}),
            "delivery_kind": (
                "json_text" if run.metadata.get("runtime_type") == "xiaox" else "node_outputs"
            )
            if assignment.get("output_schema")
            else "envelope",
            "dependency_task_ids": assignment.get("dependency_task_ids") or [],
            "required_capabilities": required or original_actions,
            "allowed_actions": actions,
            "forbidden_actions": forbidden,
            "workspace": _workspace(run),
            "budget": {"cost_units": budget},
            "deadline": _parent_deadline(parent),
        }
    )
    run.metadata[CONTRACT_KEY] = frozen
    run.add_event(
        "task.contract_frozen",
        "子任务执行合同已校验并冻结",
        {
            "task_id": task_id,
            "parent_run_id": parent.run_id,
            "contract_digest": frozen["digest"],
            "revision": frozen["revision"],
        },
    )
    return frozen


def validate_subtask_binding(
    run: Any, parent: Any, *, current_goal: bool = True
) -> SubtaskContract:
    contract = validate_contract(run.metadata.get(CONTRACT_KEY))
    context = run.metadata.get("runtime_context") or {}
    task, parent_task = task_context_of(run), task_context_of(parent)
    if (
        (contract.run_id, contract.task_id, contract.parent_run_id, contract.parent_task_id)
        != (run.run_id, task["task_id"], parent.run_id, parent_task["task_id"])
        or (contract.owner_id, contract.tenant_id, contract.mod_id) != _scope(run)
        or _scope(run) != _scope(parent)
        or contract.root_run_id != str(parent_task.get("root_run_id") or parent.run_id)
        or context.get("parent_run_id") != parent.run_id
        or context.get("parent_task_id") != contract.parent_task_id
        or context.get("task_id") != contract.task_id
        or context.get("root_run_id") != contract.root_run_id
        or task.get("root_run_id") != contract.root_run_id
        or str(context.get("employee_id") or "") != contract.employee_id
        or contract.workspace.model_dump() != _workspace(run)
        or (current_goal and contract.parent_goal_digest != parent_goal_digest(parent))
    ):
        raise SubtaskContractError(
            "subtask_binding_changed", "子任务合同的身份、执行者或父目标已改变"
        )
    if not _input_matches(run, contract) or contract.objective != run.message:
        raise SubtaskContractError("subtask_input_changed", "子任务冻结目标或输入已改变")
    if contract.relation == "continuation" and (
        task["attempt"] != parent_task["attempt"] + 1
        or (current_goal and parent.status not in {"completed", "failed", "blocked"})
    ):
        raise SubtaskContractError(
            "subtask_continuation_invalid", "原任务续办身份或前次执行状态已变化"
        )
    assignments = ((parent.metadata.get("plan") or {}).get("metadata") or {}).get(
        "assignment_contracts"
    ) or {}
    assignment = assignments.get(str(context.get("node_id") or "")) or {}
    delivery_schema = assignment.get("output_schema") or {}
    delivery_kind = (
        ("json_text" if run.metadata.get("runtime_type") == "xiaox" else "node_outputs")
        if delivery_schema
        else "envelope"
    )
    if contract.delivery_schema != delivery_schema or contract.delivery_kind != delivery_kind:
        raise SubtaskContractError("subtask_delivery_changed", "子任务交付协议与原父派工不一致")
    if contract.dependency_task_ids != (assignment.get("dependency_task_ids") or []) or (
        assignment
        and (
            assignment.get("task_id") != contract.task_id
            or assignment.get("employee_id") != contract.employee_id
            or assignment.get("objective") != contract.objective
            or (
                assignment.get("required_capabilities")
                and sorted(set(assignment["required_capabilities"]))
                != contract.required_capabilities
            )
        )
    ):
        raise SubtaskContractError(
            "subtask_assignment_changed", "子任务与原父派工的身份或依赖不一致"
        )
    validate_contract_input(contract)
    if contract.cancel_policy != "propagate":
        raise SubtaskContractError("subtask_detach_unsupported", "子任务必须服从原父任务控制")
    return contract


def check_subtask_execution(
    run: Any,
    read_run: Callable[[str], Any],
    *,
    action: str = "",
    read_control: Callable[[str], Any] | None = None,
    admitting: bool = False,
) -> None:
    """Fresh pre-effect check. Old receipts remain readable; legacy uncontracted runs stay readable.

    Only a run that carries a frozen subtask contract is gated here. Imported or
    legacy child runs keep executing under their original admission path.
    """
    context = run.metadata.get("runtime_context") or {}
    if not context.get("parent_run_id") or CONTRACT_KEY not in (run.metadata or {}):
        return
    if read_control is None:
        read_control = getattr(getattr(read_run, "__self__", None), "latest_task_control", None)
    current = run
    visited: set[str] = set()
    for _ in range(64):
        if current.run_id in visited:
            raise SubtaskContractError("subtask_parent_cycle", "子任务祖先关系存在循环")
        visited.add(current.run_id)
        control = current.metadata.get("control") or {}
        command = read_control(current.run_id) if read_control is not None else None
        if (
            (
                current.status in {"cancelled", "rejected", "paused"}
                and not (admitting and current is run and current.status == "paused")
            )
            or control.get("state")
            in {"cancelled", "cancel_requested", "paused", "pause_requested"}
            or (
                command is not None
                and command.status in {"requested", "applied"}
                and command.action in {"cancel", "pause"}
            )
        ):
            raise SubtaskContractError("subtask_parent_stopped", "原父任务已停止或暂停")
        ancestor = (current.metadata.get("runtime_context") or {}).get("parent_run_id")
        if not ancestor:
            break
        parent = _parent(current, read_run)
        contract = validate_subtask_binding(current, parent)
        if (
            current.run_id == run.run_id
            and action
            and (action not in contract.allowed_actions or action in contract.forbidden_actions)
        ):
            raise SubtaskContractError("subtask_action_denied", "动作不在冻结子任务合同范围内")
        if contract.deadline and datetime.now(UTC) >= datetime.fromisoformat(contract.deadline):
            raise SubtaskContractError(
                "subtask_deadline_exceeded", "原任务截止时间已到，未开始新操作"
            )
        current_budget = extract_ai_cost_budget_units(
            current.metadata, current.metadata.get("runtime_context")
        )
        if contract.budget.cost_units is not None and (
            current_budget is None or current_budget > contract.budget.cost_units
        ):
            raise SubtaskContractError("subtask_budget_changed", "子任务预算不得在恢复时扩张")
        current = parent
    else:
        raise SubtaskContractError("subtask_ancestry_limit", "子任务祖先深度超限")


def native_child_result_verified(child: Any, read_run: Callable[[str], Any]) -> bool:
    """Re-read native child evidence through the original receipt and goal verifier."""
    from types import SimpleNamespace

    from app.application.agent_runtime.goal_verification_task import verify_artifact_bytes
    from app.domain.task_lifecycle.agent_runtime_contract import (
        goal_evidence_snapshot,
        goal_report_coverage,
        validate_runtime_goal,
    )
    from app.domain.task_lifecycle.agent_runtime_results import (
        hierarchy_report_verified,
        model_unsettled,
    )
    from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingStore
    from app.infrastructure.xiaox.receipts import read_call_receipt

    validate_runtime_goal(child)
    binding = XiaoxBinding(child)
    if model_unsettled(binding.metadata):
        return False
    reader = SimpleNamespace(
        repository=SimpleNamespace(get=read_run), _validate_goal=XiaoxBindingStore._validate_goal
    )
    rows = []
    for call_id, call in (binding.metadata.get("calls") or {}).items():
        original = read_run(str(call.get("child_run_id") or ""))
        if original is None:
            return False
        receipt = read_call_receipt(cast("XiaoxBindingStore", reader), binding, call)
        rows.append(
            {
                **copy.deepcopy(call),
                "call_id": call_id,
                "receipt": receipt,
                "state": receipt.get("status"),
            }
        )
    result = child.final_output.get("xiaox_result") or {}
    output = str(result.get("goal_response", result.get("output")) or "")
    goal = child.metadata["runtime_goal_contract"]
    answers = goal_answers(child)
    snapshot = goal_evidence_snapshot(goal, rows, output, answers)
    report = child.metadata.get("runtime_goal_verification") or {}
    verify_artifact_bytes(rows)
    return (
        not snapshot["conflicts"]
        and hierarchy_report_verified(child.metadata, rows, report)
        and goal_report_coverage(goal, rows, output, answers, report).get("completed") is True
    )


def verify_native_employee_completion(
    run: Any, step: Any, call: Any, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any] | None:
    """Read a delegated native employee from the host's original SQL step binding."""
    import json

    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.result_verification import latest_step_call
    from app.application.agent_orchestrator.run_audit_scope import project_child_results
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.verification_readback import _report, _scope_matches
    from app.application.agent_runtime.gateway import public_runtime_result
    from app.domain.task_lifecycle.results import (
        execution_result_envelopes,
        execution_result_pending_state,
    )

    if (step.tool_id, step.action) != ("employee", "execute"):
        return None
    source = "native_employee_run"
    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return _report("inconclusive", "employee_original_run_unavailable", source)
    parent = repository.get(run.run_id)
    if parent is None or not _scope_matches(parent, step, call, context):
        return _report("failed", "employee_native_scope_changed", source)
    original = next((row for row in parent.steps if row.step_id == step.step_id), None)
    saved_call = latest_step_call(parent, original) if original is not None else None
    if (
        original is None
        or any(
            getattr(original, field) != getattr(step, field)
            for field in ("step_id", "node_id", "tool_id", "action", "params")
        )
        or saved_call is None
        or any(
            getattr(saved_call, field) != getattr(call, field)
            for field in ("call_id", "step_id", "node_id", "tool_id", "action", "params", "status")
        )
        or not saved_call.metadata.get("verification_contract")
        or saved_call.metadata.get("verification_contract")
        != call.metadata.get("verification_contract")
        or original.output != saved_call.output
        or saved_call.output != output
        or output != call.output
        or saved_call.metadata.get("verification_output_sha256") != canonical_hash(output)
        or call.metadata.get("verification_output_sha256") != canonical_hash(output)
    ):
        return _report("failed", "employee_native_call_changed", source)
    employee = str(step.params.get("employee_id") or step.params.get("pack_id") or "")
    children = []
    for identity in parent.metadata.get("child_results") or {}:
        child = repository.get(identity)
        if child is None or child.metadata.get("runtime_type") != "xiaox":
            continue
        saved = child.metadata.get("runtime_context") or {}
        if saved.get("step_id") == step.step_id and saved.get("node_id") == step.node_id:
            children.append(child)
    if not children:
        return None
    if len(children) != 1:
        return _report("failed", "employee_native_child_ambiguous", source)
    child = children[0]
    saved = child.metadata.get("runtime_context") or {}
    contract = validate_subtask_binding(child, parent)
    if (
        contract.employee_id != employee
        or saved.get("run_id") != parent.run_id
        or child.message != step.params.get("task")
        or any(
            saved.get(key) != context.get(key)
            for key in ("_actor_authorization", "_mod_authorization", "_credential_authorization")
        )
    ):
        return _report("failed", "employee_native_scope_changed", source)
    originals = project_child_results(parent, repository.get, require_verified_completion=True)
    proof = originals.get(child.run_id)
    if proof is None:
        return _report("inconclusive", "employee_native_unverified", source)
    rows = [
        row
        for row in execution_result_envelopes(output)
        if row.get("runtime") == "xiaox" and row.get("handler") == "agent"
    ]
    expected = public_runtime_result(child.final_output.get("xiaox_result") or {})
    if len(rows) != 1 or rows[0].get("run_id") != child.run_id or not expected:
        return _report("failed", "employee_native_receipt_changed", source)
    actual = {key: value for key, value in rows[0].items() if key != "deduplicated"}
    if actual.get("run_events") != expected.get("run_events"):
        events = actual.get("run_events")
        original_events = public_runtime_result(
            [event.to_dict() for event in child.events if event.event_type.startswith("runtime.")]
        )
        # The host adds this display projection after persisting the business
        # result. Later lease-release events may extend the original SQL prefix.
        if not isinstance(events, list) or events != original_events[: len(events)]:
            return _report("failed", "employee_native_receipt_changed", source)
        actual["run_events"] = expected.get("run_events")
    retained_admission = rows[0].get(
        "business_completed"
    ) is False and execution_result_pending_state(rows[0]) in {
        "queued",
        "running",
        "waiting_approval",
        "waiting_input",
    }
    if actual != expected and not retained_admission:
        return _report("failed", "employee_native_receipt_changed", source)
    completed = proof.get("success") is True and child.status == "completed"
    state = proof.get("status")
    if not completed and state not in {"queued", "running", "waiting_approval", "waiting_input"}:
        return _report("inconclusive", "employee_native_unverified", source)
    delivery = {
        "employee_id": employee,
        "agent_run_id": child.run_id,
        "task_id": contract.task_id,
        "business_success": completed,
        "status": state,
        "output": expected.get("output", "") if completed else "",
    }
    if completed and contract.delivery_kind == "json_text":
        delivery["delivery"] = json.loads(expected["output"])
    return _report(
        "verified",
        "result_verified",
        source,
        scope="business_effect" if completed else "task_admission",
        admission_verified=True,
        business_effect_verified=completed,
        task_id=child.run_id,
        assignment_task_id=step.node_id,
        contract_digest=contract.digest,
        current_child_status=state,
        **({"verified_delivery": delivery} if completed else {}),
    )
