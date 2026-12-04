"""Hierarchy control-plane adapters for the original SQL/MCP runtime.

No model call, dispatch loop or alternate task state is owned here.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingError

if TYPE_CHECKING:
    from app.infrastructure.xiaox.tools import XiaoxToolBridge


# Only optional task data is selectable. Identity, authority, network mode and
# approval policy are always inherited from the host and cannot be dropped.
CHILD_DATA_FIELDS = frozenset(
    {
        "untrusted_sources",
        "context_summary",
        "knowledge_context",
        "memory_context",
        "history",
        "task_facts",
        "business_context",
        "attachments",
        "attachment_upload_ids",
    }
)
logger = logging.getLogger(__name__)


def invoke_plan_tool(
    bridge: XiaoxToolBridge, binding: XiaoxBinding, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    from app.domain.task_lifecycle.hierarchy import (
        HierarchyError,
        hierarchy_snapshot,
        hierarchy_view,
    )
    from app.infrastructure.xiaox.plan_migrations import migration_view

    if name == "task_plan_read" and arguments.keys() - {"node_id", "offset", "limit"}:
        raise XiaoxBindingError("invalid_arguments", "读取目标树不接受任务或身份参数")
    try:
        bridge.store.receipt_snapshot(binding.run_id)
        binding = bridge.store.check_current(
            binding.run_id, generation=binding.metadata["generation"]
        )
        if name == "task_plan_revise":
            from app.domain.task_lifecycle.replanning import CRITIC_KEY

            if CRITIC_KEY not in binding.run.metadata:
                _replanning_advice(bridge, binding)
                binding = bridge.store.check_current(
                    binding.run_id, generation=binding.metadata["generation"]
                )
            binding = bridge.store.revise_hierarchy(
                binding.run_id,
                arguments,
                generation=binding.metadata["generation"],
                validator=lambda current, plan: _validate_hierarchy_capabilities(
                    bridge, current, plan
                ),
            )
        binding = bridge.store.check_current(
            binding.run_id, generation=binding.metadata["generation"]
        )
        snapshot = hierarchy_snapshot(
            binding.run.metadata.get("runtime_hierarchy"), binding.metadata.get("calls", {})
        )
        view = hierarchy_view(
            snapshot,
            **arguments
            if name == "task_plan_read"
            else {"node_id": arguments.get("parent_node_id", "root")},
        )
    except HierarchyError as exc:
        raise XiaoxBindingError(exc.code, str(exc)) from exc
    history, history_status = _hierarchy_strategy_history(bridge, binding)
    from app.domain.task_lifecycle.replanning_outcomes import original_obligations

    obligations = original_obligations(binding.run)
    return {
        "success": True,
        "verified": False,
        "planning_only": True,
        "original_goal": binding.run.metadata["runtime_goal_contract"]["request"]["text"],
        "original_obligations": obligations,
        "original_obligations_status": "frozen" if obligations else "unavailable",
        "hierarchy": view,
        "migrations": migration_view(binding.run),
        "resources": {
            "budget_units": binding.run.metadata.get("ai_cost_budget_units"),
            "spent_units": binding.run.metadata.get("ai_cost_units_total", 0),
            "reserved_units": binding.run.metadata.get("reserved_cost_units", 0),
            "max_active_children": 1,
        },
        "strategy_history": history,
        "strategy_history_recall": history_status,
        "strategy_advice": _replanning_advice(bridge, binding),
        "selectable_context_keys": sorted(CHILD_DATA_FIELDS & binding.context.keys()),
    }


def _validate_hierarchy_capabilities(
    bridge: XiaoxToolBridge, binding: XiaoxBinding, plan: dict[str, Any]
) -> None:
    """Check current catalog contracts; a plan never grants an action or approval."""
    from app.application.workflow.workflow_types import (
        PlanGraph,
        WorkflowNode,
        validate_plan_graph,
    )

    issued = {call.get("goal_node_id") for call in binding.metadata.get("calls", {}).values()}
    for node_id, node in plan["nodes"].items():
        if node_id not in issued and node.get("context_keys") is not None:
            if set(node["context_keys"]) - CHILD_DATA_FIELDS:
                raise XiaoxBindingError(
                    "hierarchy_context_invalid", "只能选择任务数据，不能移除宿主身份或授权上下文"
                )
        capability = node.get("capability")
        if capability and node_id not in issued:
            bridge._check_schema(bridge.authorized_action_spec(binding, capability), capability)
    edges = plan.get("execution_dependencies", {})
    if edges and all(plan["nodes"][key].get("capability") for key in edges):
        nodes = [
            WorkflowNode(
                node_id=key,
                tool_id=plan["nodes"][key]["capability"]["tool_id"],
                action=plan["nodes"][key]["capability"]["action"],
                depends_on=list(dependencies),
            )
            for key, dependencies in edges.items()
        ]
        if error := validate_plan_graph(
            PlanGraph(binding.run_id, binding.run.message, nodes=nodes)
        ):
            raise XiaoxBindingError("hierarchy_dependency_invalid", error)


def _sql_goal_review_history(
    bridge: XiaoxToolBridge, binding: XiaoxBinding, deadline: float
) -> list[dict[str, Any]]:
    """Recheck stored terminal plans against the current tree; never copy goals."""
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers, goal_report_coverage
    from app.domain.task_lifecycle.hierarchy import HierarchyError, hierarchy_snapshot
    from app.infrastructure.experience_readback import ReadbackUnavailable

    history: list[dict[str, Any]] = []
    for prior in bridge.store.repository.list_recent(user_id=binding.run.user_id, limit=24):
        if time.monotonic() >= deadline:
            raise ReadbackUnavailable("recall_timeout")
        if (
            prior.run_id == binding.run_id
            or tenant_id_of_run(prior) != tenant_id_of_run(binding.run)
            or mod_id_of_run(prior) != mod_id_of_run(binding.run)
            or prior.status not in {"completed", "failed", "blocked", "cancelled"}
            or not prior.metadata.get("runtime_hierarchy")
        ):
            continue
        calls = (prior.metadata.get("xiaox_runtime") or {}).get("calls", {})
        try:
            snapshot = hierarchy_snapshot(prior.metadata["runtime_hierarchy"], calls)
        except (HierarchyError, KeyError, TypeError):
            # Corrupt historical advice cannot change or block today's plan.
            continue
        report = prior.metadata.get("runtime_goal_verification") or {}
        result = prior.final_output.get("xiaox_result") or {}
        verified = (
            prior.status == "completed"
            and snapshot["completed"]
            and report.get("hierarchy_digest") == snapshot["digest"]
            and goal_report_coverage(
                prior.metadata.get("runtime_goal_contract"),
                [{"call_id": key, **call} for key, call in calls.items()],
                str(result.get("goal_response", result.get("output")) or ""),
                goal_answers(prior),
                report,
            )["completed"]
        )
        history.append(
            {
                "plan_digest": snapshot["digest"],
                "strategy": prior.metadata["runtime_hierarchy"].get("strategy"),
                "quality": snapshot.get("quality", {}),
                "cost_units": prior.metadata.get("ai_cost_units_total", 0),
                "outcome": "verified" if verified else "unverified",
                "status": prior.status,
                "source": "original_sql_goal_review",
            }
        )
        if len(history) == 5:
            break
    return history


def _hierarchy_strategy_history(
    bridge: XiaoxToolBridge, binding: XiaoxBinding
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Recall current-tree SQL reviews first, then the revocable learning view."""
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.neuro_learning import recall_replanning_experiences
    from app.infrastructure.experience_readback import ReadbackUnavailable, blocked, readback

    binding = bridge.store.check_current(binding.run_id, generation=binding.metadata["generation"])
    deadline_at = binding.metadata.get("deadline_at")
    if (
        not isinstance(deadline_at, (int, float))
        or isinstance(deadline_at, bool)
        or not math.isfinite(deadline_at)
    ):
        return blocked("original_runtime_deadline_unavailable")

    def read(deadline: float) -> list[dict[str, Any]]:
        actions = set()
        for spec in bridge.visible_actions(binding, []):
            if time.monotonic() >= deadline:
                raise ReadbackUnavailable("recall_timeout")
            actions.add((spec.tool_id, spec.action))
        if time.monotonic() >= deadline:
            raise ReadbackUnavailable("recall_timeout")
        history = _sql_goal_review_history(bridge, binding, deadline)
        if not history:
            history = recall_replanning_experiences(
                user_id=binding.run.user_id,
                tenant_id=tenant_id_of_run(binding.run),
                mod_id=mod_id_of_run(binding.run),
                allowed_actions=actions,
                limit=3,
                deadline=deadline,
            )
        if time.monotonic() >= deadline:
            raise ReadbackUnavailable("recall_timeout")
        current = bridge.store.check_current(
            binding.run_id, generation=binding.metadata["generation"]
        )
        current_actions = {
            (spec.tool_id, spec.action) for spec in bridge.visible_actions(current, [])
        }
        if current_actions != actions:
            raise ReadbackUnavailable("current_action_scope_changed")
        return history

    return readback(
        read,
        remaining_seconds=deadline_at - time.time(),
        logger=logger,
        label="replanning",
    )


def _replanning_advice(bridge: XiaoxToolBridge, binding: XiaoxBinding) -> dict[str, Any]:
    """An approved critic advises the native planner without choosing or granting actions."""
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.domain.task_lifecycle.replanning import (
        CRITIC_KEY,
        POLICY_KEY,
        current_replanning_features,
        pin_replanning_critic,
        validate_replanning_critic_pin,
    )
    from app.infrastructure.neuro_learning import scope_for
    from app.neuro_bus.routing.policy_nn import predict_replanning_outcomes

    scope = scope_for(
        {
            "user_id": binding.run.user_id,
            "tenant_id": tenant_id_of_run(binding.run),
            "mod_id": mod_id_of_run(binding.run),
        }
    )
    if CRITIC_KEY not in binding.run.metadata:
        advice = (
            None
            if binding.thread_id and POLICY_KEY not in binding.run.metadata
            else predict_replanning_outcomes(current_replanning_features(binding.run), scope=scope)
        )
        binding = bridge.store.update(
            binding.run_id,
            lambda run, _: pin_replanning_critic(run, advice),
            generation=binding.metadata["generation"],
        )
    pin = binding.run.metadata[CRITIC_KEY]
    validate_replanning_critic_pin(pin)
    identity = pin.get("identity")
    if identity is None:
        return {
            "status": "UNAVAILABLE",
            "reason": "no_approved_critic_at_task_pin",
            "permission_granted": False,
        }
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    state_identity = canonical_digest(binding.run.to_dict())
    advice = predict_replanning_outcomes(
        current_replanning_features(binding.run),
        scope=scope,
        policy_version=identity["policy_version"],
    )
    current = bridge.store.check_current(binding.run_id, generation=binding.metadata["generation"])
    if canonical_digest(current.run.to_dict()) != state_identity:
        return {
            "status": "BLOCKED",
            "reason": "original_planning_state_changed",
            "permission_granted": False,
        }
    if advice is None or any(advice.get(key) != value for key, value in identity.items()):
        return {
            "status": "BLOCKED",
            "reason": "pinned_critic_revoked_or_changed",
            "permission_granted": False,
        }
    return {
        **advice,
        "status": "ADVISORY",
        "permission_granted": False,
        "pin_sha256": pin["sha256"],
        "state_sha256": state_identity,
    }


def _task_workspace_parent_context(
    child: Any, parent: Any, context: dict[str, Any]
) -> dict[str, Any]:
    """Project only a proven host-created task workspace onto its original parent."""
    from app.application.agent_orchestrator.subtask_contracts import validate_subtask_binding
    from app.application.agent_orchestrator.unified_task import _request_fingerprint
    from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

    original = child.metadata.get("runtime_context") or {}
    ancestor = parent.metadata.get("runtime_context") or {}
    plan = child.metadata.get("plan") or {}
    steps = child.steps
    revision = child.metadata.get("plan_revision") or {}
    if revision.get("version"):
        from app.infrastructure.xiaox.plan_revisions import revised_receipt_matches

        calls = [
            call
            for call in (parent.metadata.get("xiaox_runtime") or {}).get("calls", {}).values()
            if call.get("child_run_id") == child.run_id
            and call.get("child_task_id")
            == (child.metadata.get("task_context") or {}).get("task_id")
        ]
        if len(calls) != 1 or not revised_receipt_matches(child, calls[0]):
            return context
        plan = revision["history"][0]["plan"]
        original_nodes = plan.get("nodes") or []
        if len(original_nodes) != 1:
            return context
        steps = [step for step in child.steps if step.node_id == original_nodes[0].get("node_id")]
    request = child.metadata.get("task_request")
    task_id = (child.metadata.get("task_context") or {}).get("task_id")
    nodes = plan.get("nodes") or []
    generated = {
        key: ancestor.get(key)
        for key in ("conversation_id", "workspace_id")
        if original.get(key) != ancestor.get(key)
    }
    if (
        (plan.get("metadata") or {}).get("source") != "unified_task_api"
        or not isinstance(request, dict)
        or not isinstance(task_id, str)
        or not task_id
        or original.get("task_id") != task_id
        or not generated
        or any(
            prior not in (None, "") or original.get(key) != task_id or context.get(key) != task_id
            for key, prior in generated.items()
        )
        or (
            "workspace_id" in generated and (original.get("workspace") or ancestor.get("workspace"))
        )
        or (
            "conversation_id" in generated
            and (
                any(
                    source.get("session_id")
                    or source.get("history")
                    or "_conversation_revision" in source
                    for source in (original, ancestor, context)
                )
                or child.metadata.get("_xiaox_history")
                or parent.metadata.get("_xiaox_history")
            )
        )
        or len(nodes) != 1
        or len(steps) != 1
    ):
        return context
    step = steps[0]
    from app.application.workflow.planning_graph_policy import effective_execution_policy

    if (
        request.keys() != {"tool_id", "action", "risk", "idempotent"}
        or request["risk"] not in ("low", "medium", "high")
        or type(request["idempotent"]) is not bool
    ):
        return context
    required_approvals = (plan.get("metadata") or {}).get("approval_required_node_ids") or []
    policy = effective_execution_policy(
        step.tool_id,
        step.action,
        step.params,
        risk=request["risk"],
        idempotent=request["idempotent"],
        approval_required=step.node_id in required_approvals,
    )
    if (
        (request["tool_id"], request["action"]) != (step.tool_id, step.action)
        or policy != (step.risk, step.idempotent)
        or policy != (nodes[0].get("risk"), nodes[0].get("idempotent"))
        or step.tool_id == "conversation_history"
        or any(
            nodes[0].get(key) != getattr(step, key)
            for key in ("node_id", "tool_id", "action", "params")
        )
        or child.metadata.get("task_request_fingerprint")
        != _request_fingerprint(step.tool_id, step.action, step.params)
    ):
        return context
    try:
        validate_subtask_binding(child, parent)
    except SubtaskContractError as exc:
        raise XiaoxBindingError(exc.code, str(exc)) from exc
    # The child already passed _same_owner unchanged. Only these host-generated
    # correlation fields differ from its parent; authority stays identical.
    projected = dict(context)
    for key in generated:
        if key in ancestor:
            projected[key] = ancestor[key]
        else:
            projected.pop(key, None)
    return projected


def narrow_hierarchy_actions(
    context: dict[str, Any],
    actions: list[str] | None,
    gate: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None,
    *,
    repository: Any = None,
) -> tuple[
    list[str] | None,
    Callable[[str, str, dict[str, Any]], dict[str, Any]] | None,
    list[str] | None,
]:
    """Intersect delegated authority with original SQL action ancestors.

    Context selects an existing parent; no context-supplied permission list is
    authority. Initial model admission and restored employee gates share this
    read-only check, so a nested employee cannot regain its wider pack scope.
    """
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_runtime.gateway import _same_owner
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.infrastructure.xiaox.binding import XiaoxBindingStore, canonical_digest

    parent_id = str(context.get("parent_run_id") or "")
    if not parent_id:
        return actions, gate, None
    repository = repository or get_agent_run_repository()
    owner = str(_bound_actor(context).id)
    current = repository.get(parent_id)
    if current is None:
        raise XiaoxBindingError("parent_missing", "原员工父任务不存在")
    if current.metadata.get("runtime_hierarchy"):
        raise XiaoxBindingError(
            "hierarchy_authority_changed", "员工派发必须绑定原计划的已登记业务子任务"
        )
    narrowed = set(actions) if actions is not None else None
    context_keys: set[str] | None = None
    seen: set[str] = set()
    comparison_context = context
    for _ in range(16):
        if current.run_id in seen:
            raise XiaoxBindingError("owner_changed", "员工父子任务关系形成循环")
        seen.add(current.run_id)
        _same_owner(current, comparison_context, owner, ancestor=True)
        parent_id = str((current.metadata.get("runtime_context") or {}).get("parent_run_id") or "")
        if not parent_id:
            break
        parent = repository.get(parent_id)
        if parent is None:
            raise XiaoxBindingError("parent_missing", "原员工祖先任务不存在")
        plan = parent.metadata.get("runtime_hierarchy")
        if plan:
            runtime = parent.metadata.get("xiaox_runtime") or {}
            XiaoxBindingStore._validate_goal(parent, runtime)
            task_id = (current.metadata.get("task_context") or {}).get("task_id")
            matches = [
                call
                for call in (runtime.get("calls") or {}).values()
                if call.get("child_run_id") == current.run_id
            ]
            nodes = (current.metadata.get("plan") or {}).get("nodes") or []
            if not matches or len(nodes) != 1 or len(current.steps) != 1:
                raise XiaoxBindingError("hierarchy_authority_changed", "原层级业务调用关联缺失")
            call, step, action_node = matches[0], current.steps[0], nodes[0]
            goal_node = plan["nodes"].get(call.get("goal_node_id")) or {}
            frozen_scope = call.get("narrowed_allowed_actions")
            if (
                plan.get("owner_run_id") != parent.run_id
                or call.get("child_task_id") != task_id
                or not task_id
                or goal_node.get("kind") != "atomic"
                or goal_node.get("allowed_actions") != frozen_scope
                or goal_node.get("context_keys") != call.get("context_keys")
                or (goal_node.get("capability") or {}).get("tool_id") != call.get("tool_id")
                or (goal_node.get("capability") or {}).get("action") != call.get("action")
                or canonical_digest(
                    {key: action_node.get(key) for key in ("tool_id", "action", "params")}
                )
                != call.get("fingerprint")
                or (step.node_id, step.tool_id, step.action, step.params)
                != tuple(action_node.get(key) for key in ("node_id", "tool_id", "action", "params"))
                or any(
                    any(
                        match.get(key) != call.get(key)
                        for key in (
                            "goal_node_id",
                            "child_task_id",
                            "fingerprint",
                            "narrowed_allowed_actions",
                            "context_keys",
                        )
                    )
                    for match in matches
                )
            ):
                raise XiaoxBindingError("hierarchy_authority_changed", "原层级业务授权关联已改变")
            if frozen_scope is not None:
                if not isinstance(frozen_scope, list) or any(
                    not isinstance(item, str) for item in frozen_scope
                ):
                    raise XiaoxBindingError("hierarchy_authority_changed", "原层级能力范围无效")
                narrowed = set(frozen_scope) if narrowed is None else narrowed & set(frozen_scope)
            selected = call.get("context_keys")
            if selected is not None:
                if not isinstance(selected, list) or any(
                    not isinstance(key, str) or key not in CHILD_DATA_FIELDS for key in selected
                ):
                    raise XiaoxBindingError("hierarchy_authority_changed", "原层级上下文范围无效")
                context_keys = (
                    set(selected) if context_keys is None else context_keys & set(selected)
                )
        comparison_context = _task_workspace_parent_context(current, parent, comparison_context)
        current = parent
    else:
        raise XiaoxBindingError("owner_changed", "员工父子任务关系超过宿主边界")
    selected_keys = sorted(context_keys) if context_keys is not None else None
    if narrowed is None:
        return actions, gate, selected_keys
    effective = frozenset(narrowed)

    def restricted(tool_id: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
        if f"{tool_id}.{action}" not in effective:
            return {"ok": False, "reason": "该动作超出原层级目标授权范围"}
        assert gate is not None
        return gate(tool_id, action, params)

    return sorted(effective), restricted if gate is not None else None, selected_keys


def scoped_hierarchy_data(
    data: dict[str, Any] | None, context_keys: list[str] | None
) -> dict[str, Any] | None:
    """Remove optional inherited data only; retain host identity and explicit task parameters."""
    if data is None or context_keys is None:
        return data
    excluded = CHILD_DATA_FIELDS - set(context_keys)
    return {key: value for key, value in data.items() if key not in excluded}
