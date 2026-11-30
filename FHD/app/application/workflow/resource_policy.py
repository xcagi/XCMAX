"""Trusted resource declarations and ordering hints for the existing graph executor.

This module makes no calls and owns no queue. SQL call receipts admit effects;
LangGraph still runs the selected nodes. Unknown resource declarations use a
host-wide barrier, never a model-proposed resource key.
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun


@dataclass(frozen=True)
class ResourceDemand:
    scope: str
    kind: str
    key: str
    mode: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _resource_scope(run: AgentRun) -> tuple[str, str, str]:
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    return run.user_id, tenant_id_of_run(run), mod_id_of_run(run)


def _child_origin(child: AgentRun) -> str:
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    context = child.metadata.get("runtime_context") or {}
    return canonical_hash(
        {
            "run_id": child.run_id,
            "task_id": (child.metadata.get("task_context") or {}).get("task_id"),
            "scope": _resource_scope(child),
            "origin": {
                key: context.get(key)
                for key in (
                    "parent_run_id",
                    "parent_task_id",
                    "call_id",
                    "step_id",
                    "node_id",
                    "input_sha256",
                    "_actor_authorization",
                    "_mod_authorization",
                    "_credential_authorization",
                )
            },
        }
    )


def _delegation_scope_identity(parent: AgentRun, child: AgentRun) -> bool:
    """Compare original lineage and authorization seals without granting execution."""
    original, context = (
        parent.metadata.get("runtime_context") or {},
        child.metadata.get("runtime_context") or {},
    )
    return bool(
        parent.run_id != child.run_id
        and all(_resource_scope(parent)[:2])
        and _resource_scope(parent) == _resource_scope(child)
        and context.get("parent_run_id") == parent.run_id
        and context.get("parent_task_id")
        and context.get("parent_task_id")
        == (parent.metadata.get("task_context") or {}).get("task_id")
        and (child.metadata.get("task_context") or {}).get("task_id")
        and all(
            original.get(key) == context.get(key)
            for key in ("_actor_authorization", "_mod_authorization", "_credential_authorization")
        )
    )


def _delegation_control_active(parent: AgentRun) -> bool:
    """An unresolved or stopped parent cannot lend occupation to new work."""
    return bool(
        parent.status not in {"cancelled", "rejected", "failed", "unknown", "paused"}
        and (parent.metadata.get("recovery") or {}).get("state") != "manual_reconciliation_required"
    )


def _same_delegation_scope(parent: AgentRun, child: AgentRun) -> bool:
    return _delegation_scope_identity(parent, child) and _delegation_control_active(parent)


def waiting_resource_node(steps: Sequence[Any], wait: Mapping[str, Any]) -> WorkflowNode | None:
    """Resolve the original waiting step, never a resource identity from a hint."""
    step = next(
        (
            item
            for item in steps
            if item.step_id == wait.get("step_id") and item.node_id == wait.get("node_id")
        ),
        None,
    )
    return (
        WorkflowNode(step.node_id, step.tool_id, step.action, params=step.params)
        if step is not None
        else None
    )


def resource_wait_cycle(edges: Mapping[str, set[str]]) -> list[str]:
    """Return one observed closed cycle; it does not prove permanent deadlock."""
    try:
        TopologicalSorter({key: sorted(value) for key, value in sorted(edges.items())}).prepare()
    except CycleError as exc:
        return list(reversed(exc.args[1]))  # graphlib reports successor, not wait-for, order.
    return []


def _lookup(params: dict[str, Any], path: str) -> Any:
    value: Any = params
    for key in path.split("."):
        if not key or not isinstance(value, dict) or key not in value:
            raise ValueError(f"resource parameter is unresolved: {path}")
        value = value[key]
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
        raise ValueError(f"resource parameter must identify one object: {path}")
    if "{{" in str(value):
        raise ValueError(f"resource parameter is unresolved: {path}")
    return value


def resolve_resources(node: WorkflowNode, spec: Any, *, tenant_id: str) -> list[ResourceDemand]:
    """Read only host action metadata; planner fields cannot weaken exclusivity.

    ``resources`` belongs to the registered ToolActionSpec policy. Declarations
    contain ``kind``, ``mode`` and exactly one of ``param``/``key``; ``collection``
    distinguishes record domains, and ``scope=host`` identifies shared objects.
    File paths always use their canonical host identity, including symlinks.
    """
    metadata = spec.to_dict() if hasattr(spec, "to_dict") else dict(spec or {})
    readonly = bool(
        spec
        and getattr(spec, "is_read_only_call", lambda _: metadata.get("read_only") is True)(
            node.params
        )
        and metadata.get("risk") == "low"
        and metadata.get("idempotent") is True
    )
    declarations = metadata.get("resources")
    if declarations is None:
        return [ResourceDemand("host", "*", "*", "read" if readonly else "write")]
    if not isinstance(declarations, list) or not 1 <= len(declarations) <= 32:
        raise ValueError("trusted resource declaration must contain 1..32 resources")
    demands: dict[tuple[str, str, str], ResourceDemand] = {}
    for item in declarations:
        if not isinstance(item, dict) or item.get("kind") not in {
            "file",
            "record",
            "account",
            "device",
            "business_object",
        }:
            raise ValueError("invalid trusted resource kind")
        if item.get("mode") not in {"read", "write"}:
            raise ValueError("invalid trusted resource mode")
        if ("param" in item) == ("key" in item):
            raise ValueError("resource requires exactly one parameter or constant key")
        value = _lookup(node.params, str(item["param"])) if "param" in item else item["key"]
        if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
            raise ValueError("resource key must identify an object")
        scope = str(item.get("scope") or "tenant")
        if metadata.get("data_scope") == "legacy_global":
            scope = "host"
        if scope not in {"tenant", "host"} or (scope == "tenant" and not tenant_id):
            raise ValueError("resource declaration requires a bound tenant or host scope")
        kind, key = str(item["kind"]), str(value)
        if kind == "file":
            path = Path(key)
            if not path.is_absolute():
                raise ValueError("file resource requires an absolute authorized path")
            key, scope = os.path.normcase(str(path.resolve())), "host"
        collection = str(item.get("collection") or "")
        if kind in {"record", "business_object"} and not collection:
            raise ValueError("record resource requires its trusted collection")
        # Separate length-delimited collection keys, avoiding a:b/c collision.
        key = f"{len(collection)}:{collection}:{key}" if collection else key
        mode = "read" if readonly and item["mode"] == "read" else "write"
        demand = ResourceDemand(
            "host" if scope == "host" else f"tenant:{tenant_id}", kind, key, mode
        )
        identity = (demand.scope, kind, key)
        prior = demands.get(identity)
        if prior is None or mode == "write":
            demands[identity] = demand
    return sorted(demands.values(), key=lambda item: (item.scope, item.kind, item.key))


def resources_conflict(left: ResourceDemand, right: ResourceDemand) -> bool:
    if left.mode == right.mode == "read":
        return False
    if any(item.scope == "host" and item.kind == "*" for item in (left, right)):
        return True
    return (
        left.scope == right.scope
        and (left.kind == right.kind or "*" in {left.kind, right.kind})
        and (left.key == right.key or "*" in {left.key, right.key})
    )


def _predecessors(plan: PlanGraph) -> dict[str, set[str]]:
    from app.application.workflow.dependency_contracts import node_dependency_sources
    from app.application.workflow.workflow_types import validate_plan_graph

    if error := validate_plan_graph(plan):
        raise ValueError(error)
    result = {node.node_id: node_dependency_sources(node) for node in plan.nodes}
    for node in plan.nodes:
        for target in [node.next, *(branch.target for branch in node.branches)]:
            if target is not None:
                result[target].add(node.node_id)
    return result


def critical_path(
    plan: PlanGraph,
    estimates: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    completed: Sequence[str] = (),
) -> dict[str, Any]:
    """Conservative dependency-path estimate, not a promised completion time.

    Conditional alternatives are included until their choice is known. Missing
    duration evidence gets an explicit unknown flag, never fabricated certainty.
    """
    predecessors = _predecessors(plan)
    order = list(TopologicalSorter(predecessors).static_order())
    remaining = set(order) - set(completed)
    timings, durations, unknown = dict(estimates or {}), {}, []
    for node_id in order:
        item = timings.get(node_id) or {}
        seconds = item.get("seconds")
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds)
            or seconds < 0
        ):
            seconds = 1.0
            if node_id in remaining:
                unknown.append(node_id)
        durations[node_id] = float(seconds) if node_id in remaining else 0.0
    distance: dict[str, float] = {}
    paths: dict[str, list[str]] = {}
    for node_id in order:
        source = max(sorted(predecessors[node_id]), key=lambda item: distance[item], default=None)
        distance[node_id] = durations[node_id] + (distance[source] if source else 0.0)
        paths[node_id] = (paths[source] if source else []) + (
            [node_id] if node_id in remaining else []
        )
    end = max(order, key=lambda item: distance[item])
    downstream = dict(durations)
    uncertain = set(unknown)
    for node_id in reversed(order):
        for source in predecessors[node_id]:
            downstream[source] = max(downstream[source], durations[source] + downstream[node_id])
            if node_id in uncertain:
                uncertain.add(source)
    return {
        "nodes": paths[end],
        "estimated_seconds": None if unknown else distance[end],
        "remaining_seconds_by_node": {
            node_id: None if node_id in uncertain else weight
            for node_id, weight in downstream.items()
        },
        "ordering_weight": distance[end],
        "ordering_weight_by_node": downstream,
        "unknown_duration_nodes": unknown,
        "estimate_kind": "dependency_bound_including_unselected_branches",
        "uncertainty": "unknown" if unknown else "provided_estimates_only",
    }


def select_ready_batch(
    plan: PlanGraph,
    ready_ids: Sequence[str],
    demands: Mapping[str, Sequence[ResourceDemand]],
    *,
    max_parallel: int,
    budget_units: int | None = None,
    costs: Mapping[str, int] | None = None,
    estimates: Mapping[str, Mapping[str, Any]] | None = None,
    priorities: Mapping[str, int] | None = None,
    deadlines: Mapping[str, float] | None = None,
    waiting_since: Mapping[str, float] | None = None,
    active_demands: Sequence[ResourceDemand] = (),
    completed: Sequence[str] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """Pick a bounded nonconflicting wave; original dispatch owns authority/cost.

    Aging is unbounded while priority is capped, so a continuing stream of new
    high-priority work cannot permanently displace eligible older tasks.
    """
    if isinstance(max_parallel, bool) or not 1 <= max_parallel <= 32:
        raise ValueError("parallel quota must be between 1 and 32")
    if budget_units is not None and (isinstance(budget_units, bool) or budget_units < 0):
        raise ValueError("remaining budget must be nonnegative")
    path = critical_path(plan, estimates, completed=completed)
    now = datetime.now(UTC).timestamp() if now is None else now
    priorities, deadlines, waiting_since, costs = (
        priorities or {},
        deadlines or {},
        waiting_since or {},
        costs or {},
    )
    identities = {node.node_id for node in plan.nodes}
    positions = {node.node_id: index for index, node in enumerate(plan.nodes)}
    if not set(ready_ids) <= identities:
        raise ValueError("ready set contains a foreign node")

    def score(node_id: str):
        age = max(0.0, now - waiting_since.get(node_id, now)) / 60.0
        priority = max(-100, min(100, priorities.get(node_id, 0)))
        urgent = 100 if deadlines.get(node_id, math.inf) <= now else 0
        return (
            -age - priority - urgent,
            deadlines.get(node_id, math.inf),
            -path["ordering_weight_by_node"][node_id],
            positions[node_id],
        )

    selected: list[str] = []
    occupied, blocked, reserved = list(active_demands), {}, 0
    for node_id in sorted(set(ready_ids), key=score):
        cost = costs.get(node_id, 0)
        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
            raise ValueError("resource policy requires a trusted nonnegative cost")
        resources = list(demands.get(node_id) or [ResourceDemand("host", "*", "*", "write")])
        if budget_units is not None and reserved + cost > budget_units:
            blocked[node_id] = "budget"
        elif len(selected) >= max_parallel:
            blocked[node_id] = "parallel_quota"
        elif any(resources_conflict(item, held) for item in resources for held in occupied):
            blocked[node_id] = "resource_conflict"
        else:
            selected.append(node_id)
            occupied.extend(resources)
            reserved += cost
    return {
        "ready": selected,
        "blocked": blocked,
        "reserved_cost_units": reserved,
        "critical_path": path,
    }
