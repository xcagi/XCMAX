"""Plan revision glue for the existing orchestrator and original tool ledger."""

from __future__ import annotations

import copy
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, active_plan_steps
from app.application.workflow.workflow_types import PlanGraph


def _execution_specs(plan: PlanGraph, context: dict[str, Any]) -> dict:
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    specs = {
        (node.tool_id, node.action): spec
        for node in plan.nodes
        if (spec := get_tool_action_spec(node.tool_id, node.action)) is not None
    }
    if "_actor_authorization" in context:
        from app.application.capability_catalog import authorized_tool_specs

        return authorized_tool_specs(context, include_aiopen=True, specs=specs)
    return specs


def freeze_plan_contracts(plan: PlanGraph, context: dict[str, Any] | None = None) -> None:
    """Freeze registered outputs and original acceptance without granting authority."""
    specs = _execution_specs(plan, context or {})
    contracts = plan.metadata.setdefault("node_contracts", {})
    if not isinstance(contracts, dict):
        raise ValueError("node_contracts must be an object")
    digests = {}
    for node in plan.nodes:
        spec = specs.get((node.tool_id, node.action))
        if spec is not None:
            digests[node.node_id] = spec.schema_digest
        if node.node_id in contracts:
            continue
        contracts[node.node_id] = {
            "goal_refs": [node.node_id],
            "acceptance": [node.description or f"{node.tool_id}.{node.action}"],
            "output_schema": copy.deepcopy(spec.output_schema) if spec else {},
        }
    # This field is exclusively host-derived, even when model metadata included
    # a value. Each action keeps its own digest when a graph uses several tools.
    plan.metadata["tool_schema_digests"] = digests


def freeze_revision_execution_contracts(previous: AgentRun, plan: PlanGraph) -> None:
    """Bind revised nodes to current host schemas and effective execution policy."""
    from app.application.workflow.planning_graph_policy import effective_execution_policy

    specs = _execution_specs(plan, previous.metadata.get("runtime_context") or {})
    old_steps = {step.node_id: step for step in active_plan_steps(previous)}
    old_digests = (previous.metadata["plan"].get("metadata") or {}).get("tool_schema_digests") or {}
    approvals = set(plan.metadata.get("approval_required_node_ids") or [])
    digests = {}
    for node in plan.nodes:
        old = old_steps.get(node.node_id)
        completed = old is not None and old.status == "completed"
        spec = specs.get((node.tool_id, node.action))
        if completed and node.node_id in old_digests:
            digests[node.node_id] = old_digests[node.node_id]
        elif spec is not None:
            digests[node.node_id] = spec.schema_digest
        elif not completed:
            raise ValueError("replacement capability contract is unavailable")
        if completed:
            continue
        assert spec is not None
        node.risk, node.idempotent = effective_execution_policy(
            node.tool_id,
            node.action,
            node.params,
            risk=spec.risk,
            idempotent=spec.idempotent,
            approval_required=node.node_id in approvals,
        )
    plan.metadata["tool_schema_digests"] = digests


def check_step_revision(repository: Any, run: AgentRun, step: AgentStep) -> None:
    """A stale in-process graph cannot open another tool effect after a SQL swap."""
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    current = repository.get(run.run_id)
    if current is None:
        # The existing direct StepExecution boundary admits a pristine first
        # call by saving tool.started before execution. Never recreate a lost
        # run that has already acquired progress or a revision history.
        if (
            not run.metadata.get("plan_revision")
            and not run.tool_calls
            and run.status in {"queued", "running"}
            and all(
                item.status == "pending" and not item.attempt_count and not item.started_at
                for item in run.steps
            )
            and any(item.step_id == step.step_id for item in run.steps)
        ):
            return
        raise WorkerLeaseLost("original run missing before tool admission")
    if (
        current.metadata.get("non_retryable")
        and (current.metadata.get("recovery") or {}).get("state")
        == "manual_reconciliation_required"
    ):
        raise WorkerLeaseLost("original effects require reconciliation before tool admission")
    expected = (run.metadata.get("plan_revision") or {}).get("version", 0)
    observed = (current.metadata.get("plan_revision") or {}).get("version", 0)
    if expected != observed or step.step_id not in {
        item.step_id for item in active_plan_steps(current, include_compensations=True)
    }:
        raise WorkerLeaseLost("plan revision superseded this tool admission")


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
