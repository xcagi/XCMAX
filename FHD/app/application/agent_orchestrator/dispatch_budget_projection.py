"""Project dispatch reservations from their original child Run receipts."""

from __future__ import annotations

import copy
from typing import Any, NoReturn

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.dispatch_admission import EmployeeDispatchError
from app.application.agent_orchestrator.run_models import AgentRun
from app.db.models.agent import AgentRunRecord


def budget_children(parent):
    children = {
        value["run_id"]: value
        for value in ((parent.metadata.get("dispatch_batch") or {}).get("children") or {}).values()
    }
    for child_id, receipt in (parent.metadata.get("child_results") or {}).items():
        if isinstance(receipt, dict) and "budget_units" in receipt:
            children.setdefault(child_id, {**receipt, "run_id": child_id})
    return children


def project_dispatch_budget(db, repository, run, previous) -> None:
    """Stale coordinator snapshots cannot release or recreate a child's credit."""
    from app.application.agent_orchestrator.dispatch_batch import dispatch_binding_matches
    from app.domain.task_lifecycle.budget import apply_ai_budget_metadata

    bindings = budget_children(run)
    if not bindings:
        return
    if run.metadata.get("runtime_type") == "xiaox":
        raise EmployeeDispatchError(
            "employee_budget_sources_conflict", "SDK 原调用预留不可混入另一预算来源"
        )
    reserved, spent = 0, 0
    for child_id, binding in bindings.items():
        record = db.get(AgentRunRecord, child_id)
        child = repository._record_to_run(record) if record else None
        if child is None:
            # Publication can stage the parent first in the same transaction.
            # A subsequently missing child never releases its original slice.
            reserved += binding["budget_units"]
            continue
        marker = child.metadata.get("parent_budget_reservation")
        if marker is None:
            reserved += binding["budget_units"]
            continue
        if (
            marker.get("parent_run_id") != run.run_id
            or marker.get("budget_units") != binding["budget_units"]
            or not dispatch_binding_matches(child, binding)
        ):
            raise EmployeeDispatchError("employee_budget_changed", "原子预算归属或合同已变化")
        reserved += marker["remaining_units"]
        spent += marker["accounted_units"]
    local_cost = sum(call.cost_units for call in [*run.tool_calls, *run.llm_calls])
    run.metadata["reserved_cost_units"] = reserved
    run.metadata["ai_cost_units_total"] = max(
        int(run.metadata.get("ai_cost_units_total") or 0),
        int(previous.metadata.get("ai_cost_units_total") or 0) if previous else 0,
        local_cost + spent,
    )
    apply_ai_budget_metadata(run, previous.metadata if previous else None)


def prepare_child_settlement(db, repository, child, previous):
    """Hold original parent ownership; return its projection after deriving the child marker."""
    from app.application.agent_orchestrator.dispatch_batch import dispatch_binding_matches
    from app.infrastructure.xiaox.binding import settle_dispatch_budget

    marker = child.metadata.get("parent_budget_reservation")
    old = previous.metadata.get("parent_budget_reservation") if previous else None
    if old is not None:
        if not isinstance(marker, dict) or any(
            marker.get(key) != old.get(key) for key in ("parent_run_id", "budget_units")
        ):
            raise EmployeeDispatchError("employee_budget_changed", "原预算预留身份不可更改或删除")
        # Retain the latest settlement when a still-valid worker saves an older
        # display snapshot. Only the original cost receipts below advance it.
        child.metadata["parent_budget_reservation"] = copy.deepcopy(old)
        marker = child.metadata["parent_budget_reservation"]
    elif (
        marker is not None
        and previous is not None
        and (
            previous.status not in {"queued", "planning"}
            or previous.tool_calls
            or previous.llm_calls
            or (previous.metadata.get("xiaox_runtime") or {}).get("model_requests")
        )
    ):
        raise EmployeeDispatchError("employee_budget_changed", "执行开始后不能补造父预算来源")
    if marker is None:
        return None
    parent_id = marker.get("parent_run_id") if isinstance(marker, dict) else None
    if not parent_id or parent_id == child.run_id:
        raise EmployeeDispatchError("employee_budget_changed", "预算缺少原父任务")
    db.query(AgentRunRecord).filter_by(run_id=parent_id).update(
        {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
    )
    record = db.get(AgentRunRecord, parent_id, populate_existing=True)
    parent = repository._record_to_run(record) if record else None
    binding = budget_children(parent).get(child.run_id) if parent else None
    if (
        parent is None
        or binding is None
        or binding.get("budget_units") != marker.get("budget_units")
        or not dispatch_binding_matches(child, binding)
    ):
        raise EmployeeDispatchError("employee_budget_changed", "子预算不属于原父任务的冻结合同")
    if old is None and marker != {
        "parent_run_id": parent.run_id,
        "budget_units": binding["budget_units"],
        "remaining_units": binding["budget_units"],
        "accounted_units": 0,
        "state": "held",
    }:
        raise EmployeeDispatchError("employee_budget_changed", "初始子预算回执无效")
    return parent if settle_dispatch_budget(parent, child) else None


def _registered_action_parent(
    db: Any, repository: Any, worker: AgentRun, parent_id: str, child: AgentRun
) -> AgentRun:
    """Resolve a synchronous SDK action only from its locked original call ledger."""
    from app.application.agent_orchestrator.dispatch_batch import _scope
    from app.application.agent_runtime.gateway import _same_owner
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.domain.task_lifecycle.budget import extract_ai_cost_budget_units
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    def reject() -> NoReturn:
        raise EmployeeDispatchError(
            "employee_budget_authority_missing", "子预算缺少原 SDK 登记调用与执行权证明"
        )

    if worker.metadata.get("runtime_type") != "xiaox":
        reject()
    runtime = worker.metadata.get("xiaox_runtime") or {}
    if type(runtime.get("generation")) is not int or runtime["generation"] < 1:
        reject()
    XiaoxBindingStore(repository)._validate_current(worker, runtime, runtime.get("generation"))
    db.query(AgentRunRecord).filter_by(run_id=parent_id).update(
        {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
    )
    record = db.get(AgentRunRecord, parent_id, populate_existing=True)
    parent = repository._record_to_run(record) if record else None
    if (
        not isinstance(parent, AgentRun)
        or _scope(parent) != _scope(worker)
        or _scope(child) != _scope(worker)
    ):
        reject()
    context = parent.metadata.get("runtime_context") or {}
    _same_owner(parent, worker.metadata.get("runtime_context") or {}, worker.user_id, ancestor=True)
    _same_owner(child, context, worker.user_id, ancestor=True)
    if (
        context.get("parent_run_id") != worker.run_id
        or context.get("parent_task_id")
        != (worker.metadata.get("task_context") or {}).get("task_id", worker.run_id)
        or parent.status != "running"
        or parent.metadata.get("runtime_type") == "xiaox"
    ):
        reject()
    calls = [
        call
        for call in (runtime.get("calls") or {}).values()
        if isinstance(call, dict) and call.get("child_run_id") == parent.run_id
    ]
    nodes = (parent.metadata.get("plan") or {}).get("nodes") or []
    if not calls or len(nodes) != 1 or len(parent.steps) != 1:
        reject()
    call, node, step = calls[0], nodes[0], parent.steps[0]
    budget = extract_ai_cost_budget_units(parent.metadata)
    if (
        any(alias != call for alias in calls)
        or call.get("generation") != runtime.get("generation")
        or call.get("state") not in {"submitted", "queued", "running"}
        or call.get("reservation_state") != "held"
        or type(call.get("budget_units")) is not int
        or type(call.get("reservation_units")) is not int
        or call["reservation_units"] <= 0
        or budget is None
        or budget > call["budget_units"]
        or call.get("child_task_id") != (parent.metadata.get("task_context") or {}).get("task_id")
        or (call.get("tool_id"), call.get("action")) != ("employee", "execute")
        or call.get("params") != step.params
        or canonical_digest({key: node.get(key) for key in ("tool_id", "action", "params")})
        != call.get("fingerprint")
        or (step.node_id, step.tool_id, step.action, step.params)
        != tuple(node.get(key) for key in ("node_id", "tool_id", "action", "params"))
        or list(node.get("depends_on") or []) != step.depends_on
    ):
        reject()
    hierarchy = worker.metadata.get("runtime_hierarchy")
    goal_id = call.get("goal_node_id")
    if hierarchy:
        goal = hierarchy["nodes"].get(goal_id) or {}
        capability = goal.get("capability") or {}
        allowed = call.get("narrowed_allowed_actions")
        actions = child.metadata.get("runtime_allowed_actions")
        if (
            hierarchy.get("owner_run_id") != worker.run_id
            or hierarchy.get("goal_contract_digest")
            != (worker.metadata.get("runtime_goal_contract") or {}).get("digest")
            or goal.get("kind") != "atomic"
            or (capability.get("tool_id"), capability.get("action")) != ("employee", "execute")
            or capability.get("schema_digest") != context.get("tool_schema_digest")
            or type(call.get("hierarchy_plan_version")) is not int
            or not 1 <= call["hierarchy_plan_version"] <= hierarchy["version"]
            or any(
                context.get(key) != call.get(key)
                for key in ("goal_node_id", "hierarchy_plan_version", "hierarchy_parent_node_id")
            )
            or goal.get("parent_node_id") != call.get("hierarchy_parent_node_id")
            or goal.get("allowed_actions") != allowed
            or goal.get("context_keys") != call.get("context_keys")
            or (allowed is not None and (actions is None or set(actions) - set(allowed)))
        ):
            reject()
    elif goal_id:
        reject()
    return parent


def admit_runtime_child_budget(db, repository, child) -> None:
    """Lend only the original worker's unspent slice to its SDK child in this commit."""
    from app.application.agent_orchestrator.business_write_guard import worker_run_in_session
    from app.application.agent_orchestrator.run_audit_scope import attach_child_result
    from app.domain.task_lifecycle.budget import (
        apply_ai_budget_metadata,
        extract_ai_cost_budget_units,
    )
    from app.infrastructure.xiaox.binding import reserve_dispatch_budget

    parent_id = (child.metadata.get("runtime_context") or {}).get("parent_run_id")
    if parent_id is None:
        return
    if not isinstance(parent_id, str):
        raise EmployeeDispatchError("employee_budget_authority_missing", "原父任务身份无效")
    record = db.get(AgentRunRecord, parent_id) if parent_id else None
    preview = repository._record_to_run(record) if record else None
    if preview is None or not preview.metadata.get("dispatch_contract"):
        return
    worker = worker_run_in_session(db)
    if worker is None:
        raise EmployeeDispatchError(
            "employee_budget_authority_missing", "子预算需要原员工的有效执行租约"
        )
    parent = (
        worker
        if worker.run_id == parent_id
        else _registered_action_parent(db, repository, worker, parent_id, child)
    )
    original = child.metadata.get("runtime_context") or {}
    step = next((item for item in parent.steps if item.step_id == original.get("step_id")), None)
    if (
        child.metadata.get("runtime_type") != "xiaox"
        or parent.metadata.get("runtime_type") == "xiaox"
        or original.get("run_id") != parent.run_id
        or step is None
        or step.status != "running"
        or (step.tool_id, step.action) != ("employee", "execute")
        or step.params.get("employee_id") != original.get("employee_id")
    ):
        raise EmployeeDispatchError(
            "employee_budget_authority_missing", "SDK 子预算缺少原员工执行步骤"
        )
    if child.metadata.get("dispatch_contract") != parent.metadata.get("dispatch_contract"):
        raise EmployeeDispatchError("employee_budget_changed", "SDK 子任务不可替换原员工派工合同")
    budget = extract_ai_cost_budget_units(parent.metadata)
    if budget is None:
        raise EmployeeDispatchError("employee_budget_missing", "原员工缺少明确的剩余预算")
    remaining = (
        budget
        - int(parent.metadata.get("ai_cost_units_total") or 0)
        - int(parent.metadata.get("reserved_cost_units") or 0)
    )
    apply_ai_budget_metadata(child, {"ai_cost_budget_units": max(0, remaining)})
    reserve_dispatch_budget(parent, [child])
    if not attach_child_result(parent, child):
        raise EmployeeDispatchError("employee_budget_changed", "SDK 子任务不属于原父任务范围")
    parent.metadata["child_results"][child.run_id].update(
        budget_units=child.metadata["parent_budget_reservation"]["budget_units"],
        contract_sha256=canonical_hash(child.metadata["dispatch_contract"]),
    )
    repository.save_in_session(db, parent)
