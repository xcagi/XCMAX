"""Dependency and resource admission over the original Run and SQL queue receipts."""

from __future__ import annotations

import hashlib
import json
from graphlib import CycleError, TopologicalSorter
from typing import cast

from sqlalchemy import text

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.dispatch_admission import EmployeeDispatchError
from app.application.agent_orchestrator.run_models import agent_run_from_dict
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.domain.task_lifecycle.adapters import LEASED_STATES


def validate_dispatch_dependencies(assignments: list[dict]) -> None:
    graph = {}
    for row in assignments:
        requirement = (row.get("dispatch_contract") or {}).get("requirements") or {}
        key, dependencies = requirement.get("task_id"), requirement.get("depends_on", [])
        resources = requirement.get("resource_keys", [])
        if (
            not isinstance(key, str)
            or not key.strip()
            or key in graph
            or not isinstance(dependencies, list)
            or len(dependencies) > 16
            or not isinstance(resources, list)
            or len(resources) > 32
            or any(
                not isinstance(item, str) or not item.strip() or len(item) > 4000
                for item in dependencies + resources
            )
        ):
            raise EmployeeDispatchError("employee_dispatch_invalid", "依赖或资源合同无效")
        graph[key] = dependencies
    if any(set(dependencies) - graph.keys() for dependencies in graph.values()):
        raise EmployeeDispatchError("employee_dependency_invalid", "依赖不属于原任务批次")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise EmployeeDispatchError("employee_dependency_cycle", "原派工依赖存在循环") from exc


def _read_run(db, run_id):
    record = db.get(AgentRunRecord, run_id, populate_existing=True) if run_id else None
    return agent_run_from_dict(json.loads(record.payload_json)) if record else None


def _scope(run):
    return run.user_id, tenant_id_of_run(run), mod_id_of_run(run)


def _registered_action_child(parent, child) -> bool:
    """Read durable call ownership; parked ancestors need no new execution grant."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.domain.task_lifecycle.budget import extract_ai_cost_budget_units

    if parent.metadata.get("runtime_type") != "xiaox":
        return False
    calls = [
        call
        for call in ((parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}).values()
        if isinstance(call, dict) and call.get("child_run_id") == child.run_id
    ]
    nodes = (child.metadata.get("plan") or {}).get("nodes") or []
    if not calls or len(nodes) != 1 or len(child.steps) != 1:
        return False
    call, node, step = calls[0], nodes[0], child.steps[0]
    amounts = [
        call.get(key) for key in ("budget_units", "reservation_units", "accounted_cost_units")
    ]
    budget = extract_ai_cost_budget_units(child.metadata)
    context = child.metadata.get("runtime_context") or {}
    if any(type(value) is not int or value < 0 for value in amounts):
        return False
    units, reserved, spent = cast(list[int], amounts)
    if (
        budget is None
        or budget > units
        or reserved + spent > units
        or call.get("reservation_state") not in {"held", "settled"}
    ):
        return False
    return bool(
        all(alias == call for alias in calls)
        and call.get("child_task_id") == (child.metadata.get("task_context") or {}).get("task_id")
        and context.get("parent_task_id")
        == ((parent.metadata.get("task_context") or {}).get("task_id") or parent.run_id)
        and (call.get("tool_id"), call.get("action")) == ("employee", "execute")
        and call.get("params") == step.params
        and step.params.get("employee_id")
        == (child.metadata.get("dispatch_contract") or {}).get("employee_id")
        and canonical_digest({key: node.get(key) for key in ("tool_id", "action", "params")})
        == call.get("fingerprint")
        and (step.node_id, step.tool_id, step.action, step.params)
        == tuple(node.get(key) for key in ("node_id", "tool_id", "action", "params"))
        and list(node.get("depends_on") or []) == step.depends_on
    )


def dispatch_parent_binding(parent, child) -> str:
    """Classify original SQL ownership; this never grants execution or permissions."""
    from app.application.agent_orchestrator.dispatch_batch import dispatch_binding_matches

    context = child.metadata.get("runtime_context") or {}
    contract = child.metadata.get("dispatch_contract")
    if (
        _scope(parent) != _scope(child)
        or context.get("parent_run_id") != parent.run_id
        or context.get("parent_task_id")
        != ((parent.metadata.get("task_context") or {}).get("task_id") or parent.run_id)
        or not isinstance(contract, dict)
        or not contract.get("employee_id")
        or context.get("employee_id") != contract["employee_id"]
        or any(
            context.get(key) != (parent.metadata.get("runtime_context") or {}).get(key)
            for key in (
                "_actor_authorization",
                "_credential_authorization",
                "_mod_authorization",
                "workspace_id",
            )
        )
    ):
        return ""
    marker = child.metadata.get("parent_budget_reservation") or {}
    binding = ((parent.metadata.get("dispatch_batch") or {}).get("children") or {}).get(
        (contract.get("requirements") or {}).get("task_id")
    ) or {}
    if (
        binding.get("run_id") == child.run_id
        and binding.get("task_id") == (child.metadata.get("task_context") or {}).get("task_id")
        and binding.get("plan_sha256") == child.metadata.get("plan_sha256")
        and type(binding.get("budget_units")) is int
        and binding["budget_units"] >= 0
        and marker.get("parent_run_id") == parent.run_id
        and type(marker.get("budget_units")) is int
        and marker.get("budget_units") == binding["budget_units"]
        and dispatch_binding_matches(child, binding)
    ):
        return "batch"
    if (
        contract != parent.metadata.get("dispatch_contract")
        or (parent.metadata.get("runtime_context") or {}).get("employee_id")
        != contract["employee_id"]
    ):
        return ""
    if child.metadata.get("runtime_type") != "xiaox":
        return "assignment" if _registered_action_child(parent, child) else ""
    receipt = (parent.metadata.get("child_results") or {}).get(child.run_id) or {}
    if (
        receipt.get("contract_sha256") == canonical_hash(contract)
        and type(receipt.get("budget_units")) is int
        and receipt["budget_units"] >= 0
        and marker.get("parent_run_id") == parent.run_id
        and type(marker.get("budget_units")) is int
        and marker.get("budget_units") == receipt["budget_units"]
    ):
        return "assignment"
    return ""


def dispatch_resource_owner(db, run):
    """An SDK child shares only the original worker-bound, budgeted assignment."""
    seen = set()
    for _ in range(16):
        parent = _read_run(db, (run.metadata.get("runtime_context") or {}).get("parent_run_id"))
        if (
            parent is None
            or parent.run_id in seen | {run.run_id}
            or dispatch_parent_binding(parent, run) != "assignment"
        ):
            break
        seen.add(run.run_id)
        run = parent
    return run


def dispatch_resource_denial(db, run) -> str:
    """Caller holds the queue/Run CAS; a denial defers that same queue row."""
    from app.application.agent_orchestrator.dispatch_batch import dispatch_binding_matches
    from app.application.agent_orchestrator.run_knowledge import _dispatch_outcome

    owner = dispatch_resource_owner(db, run)
    requirements = (owner.metadata.get("dispatch_contract") or {}).get("requirements") or {}
    for field, limit in (("depends_on", 16), ("resource_keys", 32)):
        values = requirements.get(field, [])
        if (
            not isinstance(values, list)
            or len(values) > limit
            or any(
                not isinstance(item, str) or not item.strip() or len(item) > 4000 for item in values
            )
        ):
            return "employee_resource_contract_invalid"
    dependencies = requirements.get("depends_on") or []
    if dependencies:
        parent = _read_run(db, (owner.metadata.get("runtime_context") or {}).get("parent_run_id"))
        bindings = (
            ((parent.metadata.get("dispatch_batch") or {}).get("children") or {}) if parent else {}
        )
        own = bindings.get(requirements.get("task_id")) or {}
        if (
            parent is None
            or _scope(parent) != _scope(owner)
            or own.get("run_id") != owner.run_id
            or not dispatch_binding_matches(owner, own)
        ):
            return "employee_dependency_binding_invalid"
        for key in dependencies:
            binding = bindings.get(key) or {}
            predecessor = _read_run(db, binding.get("run_id"))
            if (
                predecessor is None
                or _scope(predecessor) != _scope(owner)
                or (predecessor.metadata.get("runtime_context") or {}).get("parent_run_id")
                != parent.run_id
                or not dispatch_binding_matches(predecessor, binding)
            ):
                return "employee_dependency_binding_invalid"
            outcome = _dispatch_outcome(predecessor)
            if outcome is not True:
                return (
                    "employee_dependency_failed"
                    if outcome is False
                    else "employee_dependency_pending"
                )
    keys = sorted(set(requirements.get("resource_keys") or []))
    if not keys:
        return ""
    scope = _scope(owner)[1:]
    if db.get_bind().dialect.name == "postgresql":
        for key in keys:
            lock = int.from_bytes(
                hashlib.sha256(json.dumps(["dispatch-resource", *scope, key]).encode()).digest()[
                    :8
                ],
                "big",
                signed=True,
            )
            if not db.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": lock}
            ).scalar():
                return "employee_resource_busy"
    occupied = (
        db.query(AgentRunRecord.payload_json, AgentTaskExecutionRecord.state)
        .join(AgentTaskExecutionRecord, AgentTaskExecutionRecord.run_id == AgentRunRecord.run_id)
        .filter(
            AgentTaskExecutionRecord.tenant_id == scope[0],
            AgentTaskExecutionRecord.run_id != run.run_id,
            AgentTaskExecutionRecord.state.notin_(("queued", "succeeded", "completed", "rejected")),
        )
        .yield_per(100)
    )
    for payload, state in occupied:
        other = agent_run_from_dict(json.loads(payload))
        if _scope(other)[1:] != scope:
            continue
        other_owner = dispatch_resource_owner(db, other)
        other_keys = (
            (other_owner.metadata.get("dispatch_contract") or {}).get("requirements") or {}
        ).get("resource_keys") or []
        if owner.run_id == other_owner.run_id or not set(keys).intersection(other_keys):
            continue
        if dispatch_holds_resources(other, state):
            return "employee_resource_busy"
    return ""


def dispatch_holds_resources(run, state: str) -> bool:
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation

    return bool(
        state in LEASED_STATES
        or state == "unknown"
        or requires_retry_reconciliation(run)
        or (run.metadata.get("recovery") or {}).get("state") == "result_pending"
        or run.metadata.get("reserved_cost_units", 0)
    )
