"""Plan revision glue for the existing orchestrator and original tool ledger."""

from __future__ import annotations

import copy
import time
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, active_plan_steps
from app.application.workflow.workflow_types import PlanGraph


def freeze_plan_contracts(plan: PlanGraph) -> None:
    """Freeze registered outputs and original acceptance without granting authority."""
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    contracts = plan.metadata.setdefault("node_contracts", {})
    if not isinstance(contracts, dict):
        raise ValueError("node_contracts must be an object")
    for node in plan.nodes:
        prior = contracts.get(node.node_id) or {}
        if not isinstance(prior, dict):
            raise ValueError("node contract must be an object")
        spec = get_tool_action_spec(node.tool_id, node.action)
        contracts[node.node_id] = {
            **copy.deepcopy(prior),
            "goal_refs": list(dict.fromkeys([node.node_id, *(prior.get("goal_refs") or [])])),
            "acceptance": list(
                dict.fromkeys(
                    [
                        node.description or f"{node.tool_id}.{node.action}",
                        *(prior.get("acceptance") or []),
                    ]
                )
            ),
            "output_schema": copy.deepcopy(spec.output_schema) if spec else {},
        }


def check_step_revision(
    repository: Any, run: AgentRun, step: AgentStep, *, call_id: str | None = None
) -> float | None:
    """A stale in-process graph cannot open another tool effect after a SQL swap."""
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    current = repository.get(run.run_id)
    if current is None:
        raise WorkerLeaseLost("original run missing before tool admission")
    expected = (run.metadata.get("plan_revision") or {}).get("version", 0)
    observed = (current.metadata.get("plan_revision") or {}).get("version", 0)
    compensation = step.step_id in (current.metadata.get("compensation_step_ids") or []) and any(
        item.step_id == step.step_id
        and (item.node_id, item.tool_id, item.action, item.params)
        == (step.node_id, step.tool_id, step.action, step.params)
        for item in current.steps
    )
    if expected != observed or (
        not compensation
        and step.step_id not in {item.step_id for item in active_plan_steps(current)}
    ):
        raise WorkerLeaseLost("plan revision superseded this tool admission")
    if call_id is not None and not any(
        call.call_id == call_id and call.step_id == step.step_id and call.status == "running"
        for call in current.tool_calls
    ):
        raise WorkerLeaseLost("original running tool admission is no longer durable")
    if observed and (
        current.metadata.get("non_retryable")
        or (current.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        or current.status in {"paused", "cancelled", "rejected", "completed", "succeeded"}
    ):
        raise WorkerLeaseLost("current revision is stopped or awaiting effect reconciliation")
    parent_id = (current.metadata.get("runtime_context") or {}).get("parent_run_id")
    if observed and parent_id:
        parent = repository.get(str(parent_id))
        if parent is None or parent.user_id != current.user_id:
            raise WorkerLeaseLost("original revision decision owner is missing")
        command = repository.latest_task_control(parent.run_id)
        runtime = parent.metadata.get("xiaox_runtime") or {}
        deadline = runtime.get("execution_deadline_at", runtime.get("deadline_at"))
        if (
            parent.status in {"paused", "cancelled", "rejected", "failed", "completed", "succeeded"}
            or parent.metadata.get("non_retryable")
            or runtime.get("close_reason") in {"cancelled", "paused"}
            or (
                command
                and command.status in {"requested", "applied"}
                and command.action in {"cancel", "pause"}
            )
            or (deadline is not None and time.time() >= float(deadline))
        ):
            raise WorkerLeaseLost("original parent control or lifetime budget stopped the revision")
        if deadline is not None:
            return time.monotonic() + max(0.0, float(deadline) - time.time())
    return None


def local_dependency_block(
    run: AgentRun, plan: PlanGraph, step: AgentStep
) -> dict[str, Any] | None:
    """Guard declared shared-data/resource dependencies beside LangGraph's DAG."""
    from app.application.agent_orchestrator.plan_revision import failure_impact

    failed = [item.node_id for item in active_plan_steps(run) if item.status == "failed"]
    if not failed or step.node_id in failed:
        return None
    impact = failure_impact(plan, failed)
    if step.node_id not in impact.affected_node_ids:
        return None
    step.status = "skipped"
    step.error = "依赖的局部任务尚未恢复，当前节点未执行"
    run.add_event(
        "step.dependency_blocked",
        step.error,
        {"node_id": step.node_id, "root_node_ids": impact.root_node_ids},
    )
    return {
        "success": False,
        "error_code": "dependency_failed",
        "message": step.error,
        "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
    }


def record_local_failures(run: AgentRun, plan: PlanGraph) -> set[str]:
    """Save failure facts for the same native decision owner, never start a model."""
    from app.application.agent_orchestrator.plan_revision import (
        classify_local_failure,
        failure_impact,
        frozen_verified_results,
    )

    failures = [step for step in active_plan_steps(run) if step.status == "failed"]
    if not failures:
        return set()
    impact = failure_impact(plan, [step.node_id for step in failures])
    run.metadata["local_failure"] = {
        "protocol": "local_failure.v1",
        "plan_version": (run.metadata.get("plan_revision") or {}).get("version", 0),
        "failures": [classify_local_failure(run, step).model_dump() for step in failures],
        "impact": impact.model_dump(),
        "preserved_results": frozen_verified_results(run),
    }
    run.add_event(
        "plan.local_failure",
        "局部失败已记录，保留独立成果并交还原决策任务",
        {
            "root_node_ids": impact.root_node_ids,
            "affected_node_ids": impact.affected_node_ids,
            "independent_node_ids": impact.independent_node_ids,
        },
    )
    return set(impact.affected_node_ids)
