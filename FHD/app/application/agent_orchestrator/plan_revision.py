"""Revise the unexecuted part of the existing SQL-backed PlanGraph at a checkpoint.

This is an admission adapter, not an executor. LangGraph continues the admitted
graph; the original run snapshot CAS fences concurrent dispatch and edits.
"""

from __future__ import annotations

import copy
from typing import Any, cast

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.workflow.workflow_types import (
    PlanGraph,
    plan_fingerprint,
    plan_from_dict,
    plan_to_dict,
    step_plan_nodes,
    validate_plan_graph,
)

MAX_PLAN_REVISIONS = 8
_CHECKPOINT_STATES = {
    "queued",
    "blocked",
    "paused",
    "waiting_user",
    "waiting_approval",
    "waiting_input",
    "failed",
    "timed_out",
}
_APPROVAL_KEYS = {
    "approval_receipt",
    "approved_step_id",
    "approval_request_id",
    "_tool_approval_grants",
}


class PlanRevisionError(ValueError):
    """A proposal cannot safely replace the remaining graph."""


class PlanRevisionConflict(PlanRevisionError):
    """The exact snapshot or graph revision changed during admission."""


def _saved_plan(run: AgentRun) -> PlanGraph:
    plan = plan_from_dict(run.metadata.get("plan"))
    if plan is None or plan.plan_id != run.plan_id or validate_plan_graph(plan):
        raise PlanRevisionError("持久化任务图缺失或无效，不能改图")
    return plan


def frozen_node_ids(run: AgentRun) -> set[str]:
    """An attempted call is a fact even if its result is a failure or unknown."""
    return {call.node_id for call in run.tool_calls} | {
        step.node_id
        for step in run.steps
        if step.attempt_count
        or step.started_at
        or step.status in {"running", "retrying", "completed"}
    }


def affected_node_ids(plan: PlanGraph, sources: set[str]) -> set[str]:
    """Follow data/control edges; containment alone never implies execution order."""
    from app.application.workflow.dependency_contracts import node_dependency_sources

    followers: dict[str, set[str]] = {node.node_id: set() for node in plan.nodes}
    for node in plan.nodes:
        for source in node_dependency_sources(node):
            followers.setdefault(source, set()).add(node.node_id)
        followers[node.node_id].update(
            value for value in [node.next, *(branch.target for branch in node.branches)] if value
        )
    affected, pending = set(sources), list(sources)
    while pending:
        for target in followers.get(pending.pop(), ()):
            if target not in affected:
                affected.add(target)
                pending.append(target)
    return affected


def settled_compensation_nodes(run: AgentRun) -> set[str]:
    """Auxiliary undo steps remain ledger facts outside the executable graph."""
    from app.application.agent_orchestrator.dependency_recovery import compensated_call

    return {
        undo.node_id
        for call in run.tool_calls
        if not call.node_id.startswith("compensation_")
        and (undo := compensated_call(run, call)) is not None
    }


def _plan_structure(plan: PlanGraph) -> dict[str, Any]:
    snapshot = plan_to_dict(plan)
    snapshot.pop("risk_level", None)
    for item in snapshot["nodes"]:
        # Host parameter binding and current risk normalization keep their
        # original ToolCall receipts; neither can change an execution edge.
        for key in ("params", "risk", "idempotent"):
            item.pop(key, None)
    approvals = snapshot["metadata"].get("approval_required_node_ids")
    if isinstance(approvals, list):
        snapshot["metadata"]["approval_required_node_ids"] = sorted(set(approvals))
    return snapshot


def _goal_contract(node: Any) -> str:
    return canonical_hash(
        {
            "tool_id": node.tool_id,
            "action": node.action,
            "params": {
                key: value for key, value in node.params.items() if key not in node.input_bindings
            },
            "bindings": {
                key: {
                    field: value
                    for field, value in binding.items()
                    if field not in {"source", "path", "version"}
                }
                for key, binding in node.input_bindings.items()
            },
            "condition": node.condition,
            "join": node.join,
            "join_threshold": node.join_threshold,
        }
    )


def _remaining_recovery_record(previous: AgentRun, plan: PlanGraph) -> dict[str, Any] | None:
    """Prove a replacement of remaining work without rehabilitating old facts."""
    from app.application.agent_orchestrator.dependency_recovery import (
        compensated_call,
        invalidated_dependency_receipts,
    )
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        latest_step_call,
        pending_execution_receipt,
    )
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.domain.task_lifecycle.results import execution_result_requires_reconciliation

    records = previous.metadata.get("dependency_invalidations") or []
    if not any(row.get("status") == "invalid" for row in records):
        return None
    facts = invalidated_dependency_receipts(previous)
    if facts is None:
        raise PlanRevisionError("依赖恢复必须有原已核验回执与独立失效证据")
    old = _saved_plan(previous)
    before, after = ({node.node_id: node for node in graph.nodes} for graph in (old, plan))
    frozen = frozen_node_ids(previous)
    affected = set(facts["historical_affected_node_ids"]) | affected_node_ids(
        old, set(facts["source_node_ids"])
    )
    historical = affected & frozen & before.keys()
    remaining_invalid = affected_node_ids(plan, historical)
    if remaining_invalid - frozen:
        raise PlanRevisionError("剩余工作仍读取已失效或已补偿事实，不能通过改图续跑")
    prior = next(
        (
            row["remaining_recovery"]
            for row in reversed(previous.metadata.get("plan_revisions") or [])
            if row.get("remaining_recovery")
        ),
        None,
    )
    goals = (
        set(prior["goal_contracts"])
        if prior
        else {
            node_id
            for node_id in before
            if node_id not in frozen and affected_node_ids(old, {node_id}) == {node_id}
        }
    )
    if not goals or not goals <= after.keys():
        raise PlanRevisionError("剩余目标终点必须保留，不能删除目标后宣称恢复成功")
    goal_contracts = (
        prior["goal_contracts"]
        if prior
        else {node_id: _goal_contract(before[node_id]) for node_id in goals}
    )
    if any(_goal_contract(after[node_id]) != goal_contracts[node_id] for node_id in goals):
        raise PlanRevisionError("恢复不能更换剩余目标动作、静态参数或降低验收输入合同")
    source_calls = facts["source_receipts"]
    for call in previous.tool_calls:
        step = next(item for item in previous.steps if item.step_id == call.step_id)
        original = copy.deepcopy(step)
        original.params, original.output = copy.deepcopy(call.params), copy.deepcopy(call.output)
        if (
            call.status != "completed"
            or execution_result_requires_reconciliation(call.output)
            or pending_execution_receipt(call.output)
            or (
                call.call_id not in source_calls
                and not _accepted_report_valid(previous, original, call)
            )
        ):
            raise PlanRevisionError("原调用仍有未知或未核验结果，不能借局部重规划重放")
    settlements = {}
    for node_id in historical:
        step = next(item for item in previous.steps if item.node_id == node_id)
        latest_call = latest_step_call(previous, step)
        spec = get_tool_action_spec(step.tool_id, step.action)
        if step.status != "completed" or latest_call is None:
            raise PlanRevisionError("历史失效动作尚未形成确定回执")
        if (
            (latest_call.metadata.get("verification_contract") or {}).get("read_only") is True
            and spec is not None
            and spec.is_read_only_call(latest_call.params)
        ):
            continue
        undo = compensated_call(previous, latest_call)
        if undo is None:
            raise PlanRevisionError("受影响写入必须先有原补偿动作的独立成功回执")
        settlements[latest_call.call_id] = undo.call_id
    proof = {
        "protocol": "xcagi.remaining-recovery.v1",
        "run_id": previous.run_id,
        "revision": plan.revision,
        "structure_sha256": canonical_hash(_plan_structure(plan)),
        "facts": facts,
        "historical_node_ids": sorted(historical),
        "auxiliary_node_ids": sorted(settled_compensation_nodes(previous)),
        "goal_contracts": goal_contracts,
        "settlements": settlements,
        "original_calls": {
            call.call_id: canonical_hash(call.to_dict()) for call in previous.tool_calls
        },
    }
    return {**proof, "recovery_id": canonical_hash(proof)}


def remaining_dependency_recovery(run: AgentRun) -> dict[str, Any] | None:
    """Read the immutable revision proof again at each scheduling/verification gate."""
    from app.application.agent_orchestrator.dependency_recovery import (
        compensated_call,
        invalidated_dependency_receipts,
    )

    try:
        history = run.metadata.get("plan_revisions") or []
        proof = history[-1].get("remaining_recovery") if history else None
        if not isinstance(proof, dict) or not proof:
            return None
        plan = _saved_plan(run)
        calls = {call.call_id: call for call in run.tool_calls}
        nodes = {node.node_id: node for node in plan.nodes}
        if (
            proof.get("recovery_id")
            != canonical_hash({key: value for key, value in proof.items() if key != "recovery_id"})
            or proof.get("protocol") != "xcagi.remaining-recovery.v1"
            or proof.get("run_id") != run.run_id
            or proof.get("revision") != plan.revision
            or proof.get("structure_sha256") != canonical_hash(_plan_structure(plan))
            or proof.get("facts") != invalidated_dependency_receipts(run)
            or any(
                canonical_hash(calls[key].to_dict()) != value
                for key, value in proof["original_calls"].items()
            )
            or any(
                _goal_contract(nodes[key]) != value
                for key, value in proof["goal_contracts"].items()
            )
            or set(proof["auxiliary_node_ids"]) != settled_compensation_nodes(run)
        ):
            return None
        for source_id, undo_id in proof["settlements"].items():
            undo = compensated_call(run, calls[source_id])
            if undo is None or undo.call_id != undo_id:
                return None
        return proof
    except (PlanRevisionError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _assert_checkpoint(run: AgentRun) -> None:
    if run.status not in _CHECKPOINT_STATES:
        raise PlanRevisionError("任务必须先到达可恢复的安全检查点，再修改剩余计划")
    if (
        (run.metadata.get("execution") or {}).get("state") == "active"
        or any(call.status == "running" for call in run.tool_calls)
        or any(step.status in {"running", "retrying"} for step in run.steps)
    ):
        raise PlanRevisionError("仍有在途执行，不能改写正在使用的任务图")
    if (
        run.metadata.get("non_retryable")
        or (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        or any(
            output.get("outcome") == "unknown" or output.get("reconciliation_required")
            for output in [
                *(step.output for step in run.steps),
                *(call.output for call in run.tool_calls),
            ]
        )
    ):
        raise PlanRevisionError("已有副作用结果未知，须先核对原始回执，不能通过改图重做")


def _scope_context(run: AgentRun, actor_id: str, context: dict[str, Any]) -> dict[str, Any]:
    from app.application.agent_orchestrator.tool_permission import overlay_resume_context

    if not actor_id or actor_id != run.user_id:
        raise PlanRevisionError("只有原任务所有者可以修订任务图")
    saved = run.metadata.get("runtime_context") or {}
    task = run.metadata.get("task_context") or {}
    identities = {**saved, "run_id": run.run_id, "task_id": task.get("task_id") or run.run_id}
    identities.setdefault("user_id", run.user_id)
    for key in (
        "tenant_id",
        "user_id",
        "actor_id",
        "employee_id",
        "mod_id",
        "active_mod_id",
        "session_id",
        "conversation_id",
        "task_id",
        "run_id",
        "parent_run_id",
        "parent_task_id",
    ):
        if key in context and str(context[key] or "") != str(identities.get(key) or ""):
            raise PlanRevisionError(f"改图作用域不一致：{key}")
    return overlay_resume_context(saved, context)


def _revision_change(previous: AgentRun, plan: PlanGraph) -> dict[str, Any]:
    old = _saved_plan(previous)
    if (plan.plan_id, plan.intent, plan.metadata) != (old.plan_id, old.intent, old.metadata):
        raise PlanRevisionError("改图不能替换原目标、任务身份、权限、预算或验收约束")
    if plan.protocol_version < old.protocol_version or plan.protocol_version > 2:
        raise PlanRevisionError("任务图协议版本无效")
    # Canonical defaults let a v1 checkpoint acquire v2 version fields without
    # rewriting the already executed node's meaning or historical wire digest.
    normalized_old = copy.deepcopy(old)
    normalized_old.protocol_version = 2
    before = {node["node_id"]: node for node in plan_to_dict(normalized_old)["nodes"]}
    after = {node["node_id"]: node for node in plan_to_dict(plan)["nodes"]}
    frozen = frozen_node_ids(previous)
    if frozen - before.keys() - settled_compensation_nodes(previous) or any(
        before.get(key) != after.get(key) for key in frozen & before.keys()
    ):
        raise PlanRevisionError("已经派发的节点、参数、依赖、输入绑定和原始身份必须冻结")
    changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    affected = affected_node_ids(old, changed) | affected_node_ids(plan, changed)
    if affected & frozen:
        raise PlanRevisionError("修订会改变已执行节点的前置事实，必须单独核对失效与补偿")
    if not changed and [node.node_id for node in old.nodes] == [
        node.node_id for node in plan.nodes
    ]:
        raise PlanRevisionError("任务图没有需要提交的变化")
    return {
        "changed_node_ids": sorted(changed),
        "affected_node_ids": sorted(affected),
        "added_node_ids": sorted(after.keys() - before.keys()),
        "removed_node_ids": sorted(before.keys() - after.keys()),
        "frozen_node_ids": sorted(frozen),
    }


def _candidate_steps(previous: AgentRun, plan: PlanGraph, affected: set[str]) -> list[AgentStep]:
    nodes, error = step_plan_nodes(plan)
    if error:
        raise PlanRevisionError(error)
    existing = {step.node_id: step for step in previous.steps}
    frozen = frozen_node_ids(previous)
    result = []
    for node in nodes:
        prior = existing.get(node.node_id)
        if prior is not None and (node.node_id in frozen or node.node_id not in affected):
            result.append(copy.deepcopy(prior))
            continue
        result.append(
            AgentStep(
                node_id=node.node_id,
                tool_id=node.tool_id,
                action=node.action,
                params=copy.deepcopy(node.params),
                risk=node.risk,
                idempotent=node.idempotent,
                description=node.description,
                depends_on=list(node.depends_on),
                step_id=prior.step_id
                if prior
                else f"step_{canonical_hash([previous.run_id, node.node_id])[:32]}",
                max_repair_attempts=prior.max_repair_attempts if prior else 0,
            )
        )
    result.extend(
        copy.deepcopy(step)
        for step in previous.steps
        if step.node_id in settled_compensation_nodes(previous)
    )
    return result


def _revision_record(
    previous: AgentRun, plan: PlanGraph, actor_id: str, reason: str
) -> dict[str, Any]:
    old = _saved_plan(previous)
    change = _revision_change(previous, plan)
    return _revision_history(previous, old, plan, actor_id, reason, change)


def _revision_history(
    previous: AgentRun,
    old: PlanGraph,
    plan: PlanGraph,
    actor_id: str,
    reason: str,
    change: dict[str, Any],
) -> dict[str, Any]:
    record = {
        "revision": plan.revision,
        "previous_revision": old.revision,
        "actor_id": actor_id,
        "reason": reason,
        "before_plan_sha256": plan_fingerprint(old),
        "after_plan_sha256": plan_fingerprint(plan),
        "previous_plan": plan_to_dict(old),
        "previous_steps": [
            step.to_dict() for step in previous.steps if step.node_id in change["affected_node_ids"]
        ],
        "previous_approval": {
            key: copy.deepcopy(previous.metadata[key])
            for key in _APPROVAL_KEYS
            if key in previous.metadata
        },
        "previous_runtime_approval": {
            key: copy.deepcopy((previous.metadata.get("runtime_context") or {})[key])
            for key in ("_tool_approval_scope", "_tool_approval_grants")
            if key in (previous.metadata.get("runtime_context") or {})
        },
        "previous_dispatch_approval": copy.deepcopy(
            (previous.metadata.get("dispatch") or {}).get("approved_step_id")
        ),
        **change,
    }
    recovery = _remaining_recovery_record(previous, plan)
    if recovery is not None:
        record["remaining_recovery"] = recovery
    return record


def _revised_metadata(previous: AgentRun, plan: PlanGraph, history: list) -> dict[str, Any]:
    metadata = copy.deepcopy(previous.metadata)
    snapshot = plan_to_dict(plan)
    metadata["plan"], metadata["plan_revisions"] = snapshot, history
    if recovery := history[-1].get("remaining_recovery"):
        metadata["dependency_wait"] = {
            "revision": plan.revision,
            "recovery_id": recovery["recovery_id"],
        }
    if "provided_plan" in metadata:
        metadata["provided_plan"] = copy.deepcopy(snapshot)
    if "plan_sha256" in metadata:
        metadata["plan_sha256"] = canonical_hash(snapshot)
    for key in _APPROVAL_KEYS:
        metadata.pop(key, None)
    context = copy.deepcopy(metadata.get("runtime_context") or {})
    for key in ("_tool_approval_scope", "_tool_approval_grants"):
        context.pop(key, None)
    metadata["runtime_context"] = context
    if "dispatch" in metadata:
        metadata["dispatch"].pop("approved_step_id", None)
    return metadata


def assert_same_revision_structure(candidate: AgentRun, previous: AgentRun) -> None:
    """Normal parameter binding cannot silently change a v2 graph's structure."""
    old = plan_from_dict(previous.metadata.get("plan"))
    if old is None or old.protocol_version < 2:
        return
    current = plan_from_dict(candidate.metadata.get("plan"))
    if current is None:
        raise PlanRevisionError("原任务图不能通过普通保存删除")

    if _plan_structure(old) != _plan_structure(current):
        raise PlanRevisionError("任务图结构变更必须递增版本并经过原快照 CAS")


def _record_revision_events(run: AgentRun, record: dict[str, Any]) -> None:
    run.add_event(
        "workflow.graph_revised",
        "在安全检查点修订剩余任务图",
        {
            key: value
            for key, value in record.items()
            if not key.startswith("previous_") or key == "previous_revision"
        },
    )
    from app.application.agent_orchestrator.dependency_runtime import record_dependency_decisions

    record_dependency_decisions(run, {})


def stage_host_clarification_revision(
    previous: AgentRun, candidate: AgentRun, plan: PlanGraph, question: AgentStep
) -> None:
    """Version the existing host clarification builder; this does not admit it."""
    old = plan_from_dict(previous.metadata.get("plan"))
    history = previous.metadata.get("plan_revisions") or []
    if old is None or not isinstance(history, list) or len(history) >= MAX_PLAN_REVISIONS:
        raise PlanRevisionError("任务图无法继续修订，须保留当前图核对")
    plan.protocol_version = 2
    plan.previous_revision, plan.revision = old.revision, old.revision + 1
    target = str(question.params.get("target_node_id") or "")
    record = _revision_history(
        previous,
        old,
        plan,
        previous.user_id,
        "原始结果包含多个候选，等待用户选择",
        {
            "source": "host_ambiguous_reference",
            "clarification_step_id": question.step_id,
            "target_node_id": target,
            "changed_node_ids": [question.node_id],
            "affected_node_ids": sorted([question.node_id, target]),
            "added_node_ids": [question.node_id],
            "removed_node_ids": [],
            "frozen_node_ids": sorted(frozen_node_ids(previous)),
        },
    )
    references = copy.deepcopy(candidate.metadata.get("reference_clarifications"))
    candidate.metadata = _revised_metadata(previous, plan, [*copy.deepcopy(history), record])
    if references is not None:
        candidate.metadata["reference_clarifications"] = references
    _record_revision_events(candidate, record)


def valid_host_clarification_update(candidate: AgentRun, previous: AgentRun) -> bool:
    """Reproduce one host-only question from exact verified upstream receipts."""
    from app.application.agent_orchestrator.clarification import (
        _ambiguous_field,
        pause_for_ambiguous_target,
    )
    from app.application.agent_orchestrator.param_references import (
        AmbiguousReference,
        UnresolvedReference,
        _lookup,
        _tokens,
    )
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        latest_step_call,
        verified_step_output,
    )

    try:
        old, plan = _saved_plan(previous), _saved_plan(candidate)
        if (
            previous.status not in _CHECKPOINT_STATES | {"running"}
            or candidate.status != "waiting_user"
            or any(call.status == "running" for call in previous.tool_calls)
            or any(step.status in {"running", "retrying"} for step in previous.steps)
            or plan.revision != old.revision + 1
            or plan.previous_revision != old.revision
        ):
            return False
        history = candidate.metadata.get("plan_revisions") or []
        record = history[-1]
        if record.get("source") != "host_ambiguous_reference":
            return False
        question = next(
            step for step in candidate.steps if step.step_id == record["clarification_step_id"]
        )
        target = next(step for step in previous.steps if step.node_id == record["target_node_id"])
        if target.node_id in frozen_node_ids(previous):
            return False
        detail = question.params["clarification"]
        reference = detail["reference"]
        source = _tokens(reference)[0]
        destination = _ambiguous_field(target.params, reference)
        if source not in target.depends_on or not destination:
            return False
        outputs = {}
        for step in previous.steps:
            call = latest_step_call(previous, step)
            if (
                step.status == "completed"
                and call is not None
                and call.status == "completed"
                and _accepted_report_valid(previous, step, call)
            ):
                output = verified_step_output(previous, step)
                if output.get("success") is True and not output.get("reconciliation_required"):
                    outputs[step.node_id] = output
        try:
            _lookup(outputs, reference)
            return False  # A uniquely resolved value cannot justify a new question.
        except AmbiguousReference as ambiguity:
            rows = ambiguity.rows
            projections = [_lookup(outputs, reference, selected_row=row) for row in rows[:20]]
        expected = copy.deepcopy(previous)
        expected_target = next(step for step in expected.steps if step.step_id == target.step_id)
        if not pause_for_ambiguous_target(
            expected,
            expected_target,
            rows,
            field=str(destination[-1]),
            field_path=destination,
            reference=reference,
            projections=projections,
            _step_id=question.step_id,
        ):
            return False
        before, after = expected.to_dict(), candidate.to_dict()
        for key in before.keys() - {"events", "updated_at"}:
            if before[key] != after[key]:
                return False
        if (
            len(before["events"]) != len(after["events"])
            or after["events"][: len(previous.events)] != previous.to_dict()["events"]
        ):
            return False
        return all(
            left["event_type"] == right["event_type"]
            and left["message"] == right["message"]
            and left["data"] == right["data"]
            for left, right in zip(
                before["events"][len(previous.events) :],
                after["events"][len(previous.events) :],
                strict=True,
            )
        )
    except (
        PlanRevisionError,
        UnresolvedReference,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        StopIteration,
    ):
        return False


def commit_host_clarification(repository: Any, previous: AgentRun, candidate: AgentRun) -> AgentRun:
    if not valid_host_clarification_update(candidate, previous):
        raise PlanRevisionError("新增澄清必须绑定原始候选证据并保留原执行事实")
    if not repository.save_if_unchanged(candidate, previous):
        raise PlanRevisionConflict("原任务已变化，澄清图未提交，请重新核对当前回执")
    return candidate


def prepare_plan_revision(
    previous: AgentRun,
    proposed: PlanGraph,
    *,
    expected_revision: int,
    actor_id: str,
    reason: str,
    runtime_context: dict[str, Any],
    registry: dict[str, Any],
) -> AgentRun:
    """Admit a proposed remaining graph without mutating or executing the old run."""
    from app.application.agent_orchestrator.budget import (
        budget_exceeded_payload,
        extract_ai_cost_budget_units,
    )
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.workflow.planning_graph_policy import validate_required_params

    _assert_checkpoint(previous)
    old = _saved_plan(previous)
    if type(expected_revision) is not int or old.revision != expected_revision:
        raise PlanRevisionConflict("任务图版本已改变，请读取当前版本重新规划")
    history = previous.metadata.get("plan_revisions") or []
    if not isinstance(history, list) or len(history) >= MAX_PLAN_REVISIONS:
        raise PlanRevisionError("任务图重规划次数已达到限制，保留当前图等待核对")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        raise PlanRevisionError("必须提供明确且有界的改图原因")
    context = _scope_context(previous, actor_id, runtime_context)
    plan = copy.deepcopy(proposed)
    plan.protocol_version = 2
    plan.revision, plan.previous_revision = old.revision + 1, old.revision
    if error := validate_plan_graph(plan):
        raise PlanRevisionError(error)
    if error := validate_required_params(plan, registry):
        raise PlanRevisionError(error)
    # Required approval nodes retain their host-applied risk elevation.
    required = set(old.metadata.get("approval_required_node_ids") or [])
    for node in plan.nodes:
        if node.node_id in required:
            node.risk = "high"
    record = _revision_record(previous, plan, actor_id, reason.strip())
    frozen = set(record["frozen_node_ids"])
    estimated_cost = 0
    for node in plan.nodes:
        if node.node_id in frozen or (node.tool_id, node.action) == ("clarify", "ask"):
            continue
        denial = actor_tool_denial(node.tool_id, node.action, context, node.params)
        if denial is not None:
            raise PlanRevisionError(f"当前权限不允许执行节点 {node.node_id}")
        action = registry[node.tool_id]["actions"][node.action]
        cost = action.get("cost_units", 0)
        if type(cost) is not int or cost < 0:
            raise PlanRevisionError(f"节点 {node.node_id} 的受信成本合同无效")
        estimated_cost += cost
    budget_probe = copy.deepcopy(previous)
    limit = extract_ai_cost_budget_units(previous.metadata, context)
    if limit is not None:
        budget_probe.metadata["ai_cost_budget_units"] = limit
    if budget_exceeded_payload(
        budget_probe, additional_cost_units=estimated_cost, scope="plan_revision"
    ):
        raise PlanRevisionError("修订后的剩余任务超出原预算，不能扩大授权额度")
    candidate = copy.deepcopy(previous)
    candidate.steps = _candidate_steps(previous, plan, set(record["affected_node_ids"]))
    candidate.metadata = _revised_metadata(previous, plan, [*copy.deepcopy(history), record])
    # Existing budget/usage and control state are retained. Normal execution
    # performs its live admission again; an edit never schedules itself.
    # Persist the new safe projection with the same graph CAS. A later ordinary
    # save could race dispatch and leave the UI showing a superseded graph.
    _record_revision_events(candidate, record)
    return candidate


def valid_plan_revision_update(candidate: AgentRun, previous: AgentRun) -> bool:
    """Repository invariant: only an exact CAS can retire unexecuted steps."""
    try:
        _assert_checkpoint(previous)
        old, plan = _saved_plan(previous), _saved_plan(candidate)
        if plan.revision != old.revision + 1 or plan.previous_revision != old.revision:
            return False
        history = candidate.metadata.get("plan_revisions")
        prior_history = previous.metadata.get("plan_revisions") or []
        if (
            not isinstance(history, list)
            or not history
            or history[:-1] != prior_history
            or len(history) > MAX_PLAN_REVISIONS
        ):
            return False
        record = history[-1]
        if not isinstance(record, dict) or record.get("actor_id") != previous.user_id:
            return False
        reason = record.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            return False
        if record != _revision_record(previous, plan, previous.user_id, reason):
            return False
        expected_steps = _candidate_steps(previous, plan, set(record["affected_node_ids"]))
        if [step.to_dict() for step in candidate.steps] != [
            step.to_dict() for step in expected_steps
        ]:
            return False
        before, after = previous.to_dict(), candidate.to_dict()
        for key in before.keys() - {"steps", "metadata", "events", "updated_at"}:
            if before[key] != after.get(key):
                return False
        from app.application.agent_orchestrator.dependency_runtime import dependency_projection

        projection = dependency_projection(candidate)
        expected_metadata = _revised_metadata(previous, plan, history)
        expected_metadata["dependency_projection_sha256"] = canonical_hash(projection)
        if candidate.metadata != expected_metadata:
            return False
        if (
            after["events"][:-2] != before["events"]
            or len(after["events"]) != len(before["events"]) + 2
        ):
            return False
        event, graph_event = candidate.events[-2:]
        observation_keys = {
            "harness",
            "trace_id",
            "span_id",
            "parent_span_id",
            "request_id",
            "task_id",
            "run_id",
            "trace_flags",
            "trace_state",
        }

        def event_matches(observation: Any, kind: str, data: dict[str, Any]) -> bool:
            return (
                observation.event_type == kind
                and observation.run_id == candidate.run_id
                and observation.data.get("run_id") == candidate.run_id
                and observation.data.get("task_id")
                == str(
                    (candidate.metadata.get("task_context") or {}).get("task_id")
                    or candidate.run_id
                )
                and {
                    key: value
                    for key, value in observation.data.items()
                    if key not in observation_keys
                }
                == data
            )

        return event_matches(
            event,
            "workflow.graph_revised",
            {
                key: value
                for key, value in record.items()
                if not key.startswith("previous_") or key == "previous_revision"
            },
        ) and event_matches(
            graph_event, "workflow.dependencies", {**projection, "sequence": len(after["events"])}
        )
    except (PlanRevisionError, ValueError, TypeError, KeyError, AttributeError):
        return False


def commit_plan_revision(repository: Any, previous: AgentRun, candidate: AgentRun) -> AgentRun:
    if not valid_plan_revision_update(candidate, previous):
        raise PlanRevisionError("改图候选破坏了原始身份、账本、回执或权限约束")
    if not repository.save_if_unchanged(candidate, previous):
        raise PlanRevisionConflict("任务执行或图版本已变化；原有效图保持不变，请重新读取")
    return candidate


def revise_plan(repository: Any, run_id: str, proposed: PlanGraph, **kwargs: Any) -> AgentRun:
    previous = cast(AgentRun | None, repository.get(run_id))
    if previous is None:
        raise PlanRevisionError("原任务不存在")
    candidate = prepare_plan_revision(previous, proposed, **kwargs)
    return commit_plan_revision(repository, previous, candidate)
