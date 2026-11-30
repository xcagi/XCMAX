"""Revision guards for the existing run snapshot and SQL queue transaction.

The active plan, history and receipts remain in AgentRunRecord.payload_json.
There is no second plan ledger: the original repository's complete-snapshot
CAS is the publication fence, and the original queue owns dispatch leases.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.domain.task_lifecycle.adapters import LegacyTransitionError

if TYPE_CHECKING:
    from app.application.agent_orchestrator.plan_revision import PlanRevision


def revision_version(run: AgentRun) -> int:
    state = run.metadata.get("plan_revision") or {}
    value = state.get("version", 0)
    if type(value) is not int or value < 0:
        raise ValueError("invalid plan revision version")
    return value


def _operation(step: AgentStep) -> tuple[str, str, dict[str, Any]]:
    return step.tool_id, step.action, step.params


def _safe_no_effect_failure(run: AgentRun) -> bool:
    from app.application.agent_orchestrator.plan_revision import replacement_effects_safe

    return all(replacement_effects_safe(run, step) for step in run.steps if step.status == "failed")


def prepare_plan_revision(previous: AgentRun, revision: PlanRevision) -> AgentRun:
    """Build an immutable-evidence candidate; publication still requires CAS."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.plan_revision import (
        plan_fingerprint,
        validate_and_apply_revision,
    )
    from app.application.agent_orchestrator.result_verification import verification_blocked
    from app.application.agent_orchestrator.task_plan import UnifiedTaskPlanMixin

    if previous.status not in {"failed", "timed_out", "blocked"}:
        raise ValueError("plan revision requires a stopped failed original run")
    if previous.metadata.get("compensation_pending_node_ids"):
        raise ValueError("pending compensation requires independent verification")
    if (
        (previous.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        or previous.metadata.get("stream_interruption")
        or (
            (previous.metadata.get("non_retryable") or verification_blocked(previous))
            and not _safe_no_effect_failure(previous)
        )
        or any(step.status in {"running", "retrying"} for step in previous.steps)
        or any(call.status == "running" for call in previous.tool_calls)
    ):
        raise ValueError("in-flight or unknown original effects require reconciliation")
    snapshot = previous.metadata.get("plan")
    if not isinstance(snapshot, dict):
        raise ValueError("original durable plan is missing")
    version = revision_version(previous)
    if revision.base_version != version:
        raise ValueError("plan revision base is stale")
    original_graph = UnifiedTaskPlanMixin.plan_from_snapshot(snapshot)
    graph = validate_and_apply_revision(original_graph, revision, previous)
    run = copy.deepcopy(previous)
    state = copy.deepcopy(previous.metadata.get("plan_revision") or {})
    old_steps = {step.node_id: step for step in previous.steps}
    replaced = set(revision.replacements)
    superseded = set(state.get("superseded_step_ids") or [])
    superseded.update(old_steps[node_id].step_id for node_id in replaced)
    operations = dict(state.get("business_operation_step_ids") or {})
    active = {node.node_id: node for node in graph.nodes}
    required_approvals = set(graph.metadata.get("approval_required_node_ids") or [])
    for step in run.steps:
        if step.step_id in superseded:
            step.status = "skipped"
        elif step.node_id in active:
            node = active[step.node_id]
            step.depends_on = list(node.depends_on or [])
            step.params = copy.deepcopy(node.params or {})
            if (
                step.status == "skipped"
                and not any(call.step_id == step.step_id for call in previous.tool_calls)
                and any(
                    event.event_type == "step.dependency_blocked"
                    and event.data.get("node_id") == step.node_id
                    for event in previous.events
                )
            ):
                step.status, step.error = "pending", ""
    for node in graph.nodes:
        if node.node_id in old_steps:
            continue
        step = AgentOrchestrator._step_from_node(node)
        if node.node_id in required_approvals:
            step.risk = "high"
        step.step_id = "step_rev_" + canonical_hash([run.run_id, version + 1, node.node_id])[:32]
        for old_id, replacement_ids in revision.replacements.items():
            old = old_steps[old_id]
            if node.node_id in replacement_ids and _operation(old) == _operation(step):
                operations[step.step_id] = operations.get(old.step_id, old.step_id)
                break
        run.steps.append(step)
    history = list(state.get("history") or [])
    history.append(
        {
            "base_version": version,
            "version": version + 1,
            "proposal": revision.model_dump(mode="json"),
            "plan": copy.deepcopy(snapshot),
            "fingerprint": plan_fingerprint(graph),
            "base_fingerprint": plan_fingerprint(original_graph),
            "status": previous.status,
            "error": previous.error,
            "final_output": copy.deepcopy(previous.final_output),
            "approval_receipt": copy.deepcopy(previous.metadata.get("approval_receipt")),
            "dispatch": copy.deepcopy(previous.metadata.get("dispatch")),
            "local_failure": copy.deepcopy(previous.metadata.get("local_failure")),
        }
    )
    state.update(
        version=version + 1,
        history=history,
        superseded_step_ids=sorted(superseded),
        business_operation_step_ids=operations,
    )
    run.metadata["plan_revision"] = state
    run.metadata["plan"] = UnifiedTaskPlanMixin._plan_snapshot(graph)
    run.metadata["plan_sha256"] = canonical_hash(run.metadata["plan"])
    for key in ("approval_receipt", "non_retryable", "local_failure"):
        run.metadata.pop(key, None)
    if "dispatch" in run.metadata:
        run.metadata["dispatch"] = {"state": "queued"}
    run.status, run.error, run.final_output = "queued", "", {}
    run.add_event(
        "plan.revision_committed",
        "原任务计划已原子修订，等待原调度器继续",
        {
            "base_version": version,
            "version": version + 1,
            "superseded_step_ids": sorted(superseded),
        },
    )
    return run


def validate_revision_update(run: AgentRun, previous: AgentRun) -> None:
    """Recompute graph and authority from the locked original, never trust a flag."""
    from app.application.agent_orchestrator.budget import (
        apply_ai_budget_metadata,
        extract_ai_cost_budget_units,
    )
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.plan_revision import PlanRevision
    from app.application.agent_orchestrator.redecomposition import (
        validate_redecomposition_candidate,
    )
    from app.application.workflow.workflow_types import plan_from_dict

    state = run.metadata.get("plan_revision") or {}
    old_history = (previous.metadata.get("plan_revision") or {}).get("history") or []
    history = state.get("history") or []
    if (
        revision_version(run) != revision_version(previous) + 1
        or len(history) != len(old_history) + 1
        or history[:-1] != old_history
    ):
        raise ValueError("plan history must append exactly one sequential revision")
    revision = PlanRevision.model_validate(history[-1].get("proposal"))
    attempts = (previous.metadata.get("plan_revision") or {}).get("attempts") or []
    if not any(
        row.get("base_version") == revision.base_version
        and row.get("proposal_digest") == canonical_hash(revision.model_dump(mode="json"))
        for row in attempts
    ):
        raise ValueError("plan revision requires its original durable attempt reservation")
    expected = prepare_plan_revision(previous, revision)
    if run.metadata.get("ai_cost_budget_units") != expected.metadata.get("ai_cost_budget_units"):
        proposed = run.metadata.get("ai_cost_budget_units")
        original_limit = extract_ai_cost_budget_units(previous.metadata)
        if (
            type(proposed) is not int
            or proposed < 0
            or (original_limit is not None and proposed > original_limit)
        ):
            raise ValueError("revision may tighten but cannot reset the original budget")
        apply_ai_budget_metadata(expected, {"ai_cost_budget_units": proposed})
    graph = plan_from_dict(expected.metadata["plan"])
    assert graph is not None
    validate_redecomposition_candidate(
        previous,
        graph,
        estimated_cost_units=revision.estimated_cost_units,
        estimated_duration_ms=revision.estimated_duration_ms,
    )
    before, after = expected.to_dict(), run.to_dict()
    for value in (before, after):
        value.pop("events")
        value.pop("updated_at")
    if before != after:
        raise ValueError("revision changed original authority, budget, evidence or active graph")
    prior_events = {event.event_id: event.to_dict() for event in previous.events}
    candidate_events = {event.event_id: event.to_dict() for event in run.events}
    if any(candidate_events.get(key) != value for key, value in prior_events.items()):
        raise ValueError("revision cannot remove or rewrite original events")


def _verified_reference_binding(run: AgentRun, previous: AgentRun) -> bool:
    """Materialize parameters from original accepted receipts without revising topology."""
    from app.application.agent_orchestrator.param_references import (
        host_reference_params,
        resolve_references,
        unresolved_placeholders,
    )
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        step_verification_blocked,
        verified_step_output,
    )
    from app.application.agent_orchestrator.run_models import active_plan_steps
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    before, after = (
        copy.deepcopy(previous.metadata.get("plan")),
        copy.deepcopy(run.metadata.get("plan")),
    )
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    old_nodes, nodes = before.get("nodes") or [], after.get("nodes") or []
    if len(old_nodes) != len(nodes):
        return False
    outputs = {
        step.node_id: verified_step_output(previous, step)
        for step in active_plan_steps(previous)
        if step.status == "completed"
        and (call := latest_step_call(previous, step)) is not None
        and call.metadata.get("verification_contract")
        and not step_verification_blocked(previous, step)
        and verified_step_output(previous, step).get("success") is True
    }
    current_steps = {step.node_id: step for step in active_plan_steps(run)}
    for old, new in zip(old_nodes, nodes, strict=True):
        original_params, concrete = old.pop("params", {}), new.pop("params", {})
        if original_params == concrete:
            continue
        if old != new or old.get("node_id") not in current_steps:
            return False
        step = current_steps[old["node_id"]]
        host, deferred = host_reference_params(
            str(old.get("tool_id")), str(old.get("action")), original_params
        )
        spec = get_tool_action_spec(str(old.get("tool_id")), str(old.get("action")))
        problems: list[str] = []
        resolved = resolve_references(host, outputs, problems, spec.input_schema if spec else None)
        if problems or unresolved_placeholders(resolved):
            return False
        for path, original in deferred:
            target = resolved
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = original
        if concrete != resolved or step.params != concrete:
            return False
    return before == after


def preserve_revision_evidence(
    run: AgentRun,
    previous: AgentRun,
    *,
    allow_revision: bool,
    allow_cas: bool,
) -> None:
    """Reject uncommitted graph changes and retain late evidence behind the fence."""
    old_state = previous.metadata.get("plan_revision") or {}
    state = run.metadata.get("plan_revision") or {}
    old_version, version = revision_version(previous), revision_version(run)
    if allow_revision:
        validate_revision_update(run, previous)
        return
    if version > old_version:
        raise ValueError("plan revision requires the original atomic publication CAS")
    if version < old_version:
        from app.application.agent_orchestrator.business_action_ledger import canonical_hash

        calls = {call.call_id: call for call in previous.tool_calls}
        incoming = list(run.tool_calls)
        run.__dict__.update(copy.deepcopy(previous.__dict__))
        for call in incoming:
            original = calls.get(call.call_id)
            if original is None or call.to_dict() == original.to_dict():
                continue
            immutable = (
                "call_id",
                "step_id",
                "node_id",
                "tool_id",
                "action",
                "params",
                "started_at",
            )
            if any(getattr(call, key) != getattr(original, key) for key in immutable):
                raise ValueError("late receipt does not match its originally issued call")
            receipt_digest = canonical_hash(call.to_dict())
            if any(
                event.event_type == "plan.late_receipt_observed"
                and event.data.get("receipt_digest") == receipt_digest
                for event in run.events
            ):
                continue
            # Keep conflicting terminal evidence as an observation, never overwrite
            # the original receipt or reactivate a replaced node from its response.
            run.add_event(
                "plan.late_receipt_observed",
                "旧计划迟到回执已保留，当前计划等待独立对账",
                {
                    "call_id": call.call_id,
                    "source_version": version,
                    "receipt_digest": receipt_digest,
                    "receipt": call.to_dict(),
                },
            )
            run.metadata["non_retryable"] = True
            run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
            if run.status not in {
                "completed",
                "succeeded",
                "cancelled",
                "rejected",
                "failed",
                "timed_out",
            }:
                run.status = "blocked"
                run.error = "superseded plan receipt requires reconciliation"
        return
    if not (old_state or state):
        return
    for key in ("history", "superseded_step_ids", "business_operation_step_ids"):
        if state.get(key, []) != old_state.get(key, []):
            raise ValueError("active revision history and execution fence are immutable")
    old_attempts, attempts = old_state.get("attempts") or [], state.get("attempts") or []
    if attempts[: len(old_attempts)] != old_attempts:
        if allow_cas:
            raise ValueError("original revision attempts cannot be removed or edited")
        state["attempts"] = copy.deepcopy(old_attempts)
    elif attempts != old_attempts and not allow_cas:
        raise ValueError("re-decomposition attempts require the original snapshot CAS")
    if old_state.get("limits") is not None and state.get("limits") != old_state["limits"]:
        if allow_cas:
            raise ValueError("original revision limits cannot change")
        state["limits"] = copy.deepcopy(old_state["limits"])
    if run.metadata.get("plan") != previous.metadata.get("plan"):
        if not _verified_reference_binding(run, previous):
            raise ValueError(
                "active plan can only change in an atomic revision or verified reference binding"
            )
        from app.application.agent_orchestrator.business_action_ledger import canonical_hash

        run.metadata["plan_sha256"] = canonical_hash(run.metadata["plan"])
    run.metadata["plan_revision"] = state
    superseded = set(old_state.get("superseded_step_ids") or [])
    previous_steps = {step.step_id: step for step in previous.steps}
    for step in run.steps:
        if step.step_id in superseded:
            step.__dict__.update(copy.deepcopy(previous_steps[step.step_id].__dict__))


def validate_revision_parent(
    previous: AgentRun,
    parent: AgentRun | None,
    parent_previous: AgentRun | None,
    *,
    candidate: AgentRun | None = None,
) -> None:
    import math
    import time

    from app.application.agent_orchestrator.budget import (
        budget_exceeded_payload,
        extract_ai_cost_budget_units,
    )
    from app.application.agent_runtime.verification_budget import verification_reserve
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled

    if (parent is None) != (parent_previous is None):
        raise ValueError("parent candidate and original snapshot must be supplied together")
    parent_id = (previous.metadata.get("runtime_context") or {}).get("parent_run_id")
    if parent_id and parent is None:
        raise ValueError("delegated revision requires its original parent budget CAS")
    if parent is None or parent_previous is None:
        return
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    if (
        (previous.metadata.get("runtime_context") or {}).get("parent_run_id") != parent.run_id
        or parent.run_id != parent_previous.run_id
        or previous.user_id != parent_previous.user_id
        or tenant_id_of_run(previous) != tenant_id_of_run(parent_previous)
        or mod_id_of_run(previous) != mod_id_of_run(parent_previous)
    ):
        raise ValueError("plan revision parent does not match the original owned task")
    metadata = parent_previous.metadata.get("xiaox_runtime") or {}
    if (
        parent_previous.status != "running"
        or parent_previous.metadata.get("runtime_type") != "xiaox"
        or metadata.get("revoked")
        or metadata.get("active_phase") == "verification"
        or metadata.get("waiting_input")
        or model_unsettled(metadata)
    ):
        raise ValueError("original native decision owner is not active and settled")
    expires = metadata.get("expires_at")
    if expires is not None and (
        type(expires) not in (int, float) or not math.isfinite(expires) or time.time() >= expires
    ):
        raise ValueError("original native decision authorization has expired")
    deadline = metadata.get("execution_deadline_at", metadata.get("deadline_at"))
    if deadline is not None and (
        type(deadline) not in (int, float) or not math.isfinite(deadline) or time.time() >= deadline
    ):
        raise ValueError("original native decision deadline has expired")
    calls = metadata.get("calls") or {}
    target = (previous.metadata.get("task_context") or {}).get("task_id")
    original_calls = [
        call
        for call in calls.values()
        if call.get("child_task_id") == target and call.get("child_run_id") == previous.run_id
    ]
    if not target or not original_calls:
        raise ValueError("parent has no originally delegated call for this child")
    candidate_calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    if set(candidate_calls) != set(calls) or any(
        not isinstance(row, dict) for row in candidate_calls.values()
    ):
        raise ValueError("revision cannot add or remove parent calls")
    changed = [candidate_calls[key] for key, call in calls.items() if call in original_calls]
    reservation = changed[0].get("reservation_units")
    if type(reservation) is not int or reservation < 0:
        raise ValueError("revision reservation is invalid")
    child_limit = extract_ai_cost_budget_units(previous.metadata)
    remaining_child = (
        max(child_limit - int(previous.metadata.get("ai_cost_units_total") or 0), 0)
        if child_limit is not None
        else None
    )
    if remaining_child is not None and reservation > remaining_child:
        raise ValueError("revision cannot increase the original child cost envelope")
    if candidate is None or candidate.metadata.get("ai_cost_budget_remaining_units") != reservation:
        raise ValueError("revised child budget must equal its original parent reservation")
    if budget_exceeded_payload(previous, additional_cost_units=reservation, scope="plan_revision"):
        raise ValueError("revision exceeds the original child budget")
    old_reserved = parent_previous.metadata.get("reserved_cost_units", 0)
    already = original_calls[0].get("reservation_units", 0)
    if type(old_reserved) is not int or type(already) is not int or min(old_reserved, already) < 0:
        raise ValueError("original parent reservation is invalid")
    total = max(old_reserved - already, 0) + reservation
    _calls, review_cost = verification_reserve(metadata)
    if budget_exceeded_payload(
        parent_previous, additional_cost_units=total + review_cost, scope="plan_revision"
    ):
        raise ValueError("revision exceeds the original parent budget")
    expected = copy.deepcopy(parent_previous)
    for key, call in calls.items():
        if call in original_calls:
            expected.metadata["xiaox_runtime"]["calls"][key].update(
                state="queued", reservation_units=reservation, reservation_state="held"
            )
    expected.metadata["reserved_cost_units"] = total
    actual, unchanged = parent.to_dict(), expected.to_dict()
    actual.pop("updated_at")
    unchanged.pop("updated_at")
    if actual != unchanged:
        raise ValueError("parent revision may only reserve the original delegated call budget")


class RevisionConflict(LegacyTransitionError):
    """Rollback the complete publication when either original snapshot changed."""


__all__ = [
    "prepare_plan_revision",
    "preserve_revision_evidence",
    "revision_version",
    "validate_revision_parent",
    "validate_revision_update",
]
