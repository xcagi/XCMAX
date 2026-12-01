"""Original-run counters and verified progress survive alternative plan proposals."""

from __future__ import annotations

import copy

import pytest

from app.application.agent_orchestrator.redecomposition import (
    RedecompositionBlocked,
    build_redecomposition_context,
    recovery_learning_candidate,
    recovery_learning_metadata,
    reserve_redecomposition_attempt,
    validate_redecomposition_candidate,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict


def original():
    plan = PlanGraph(
        "original-plan",
        "Read both sheets and calculate the total",
        nodes=[
            WorkflowNode("failed", "excel_analysis", "read", {"sheet": "one"}, idempotent=True),
            WorkflowNode(
                "independent", "excel_analysis", "read", {"sheet": "two"}, idempotent=True
            ),
            WorkflowNode("dependent", "calculator", "sum", {}, depends_on=["failed"]),
        ],
    )
    run = AgentRun(user_id="owner", message=plan.intent, plan_id=plan.plan_id)
    run.metadata["plan"] = plan_to_dict(plan)
    run.metadata["runtime_context"] = {"tenant_id": "7", "parent_run_id": "native-parent"}
    run.steps = [
        AgentStep(
            node.node_id,
            node.tool_id,
            node.action,
            params=copy.deepcopy(node.params),
            depends_on=list(node.depends_on),
            idempotent=node.idempotent,
            status="failed" if node.node_id == "failed" else "pending",
            output={"success": False, "error_code": "unsupported_operation"}
            if node.node_id == "failed"
            else {},
        )
        for node in plan.nodes
    ]
    return run, plan


def reserve(run, identity, version=0, **proposal):
    return reserve_redecomposition_attempt(
        run, attempt_id=identity, expected_version=version, proposal=proposal
    )


def assert_blocked(code, action):
    with pytest.raises(RedecompositionBlocked) as caught:
        action()
    assert caught.value.code == code


def test_attempt_replay_retains_the_original_identity_and_reservation():
    run, _ = original()
    record = reserve(run, "proposal-1", replacement="alternate")
    snapshot = copy.deepcopy(run.metadata)
    assert reserve(run, "proposal-1", replacement="alternate") == record
    assert run.metadata == snapshot
    assert len(run.metadata["plan_revision"]["attempts"]) == 1
    assert_blocked(
        "revision_attempt_conflict",
        lambda: reserve(run, "proposal-1", replacement="different"),
    )
    assert run.metadata == snapshot


def test_cumulative_attempts_do_not_reset_when_plan_version_changes():
    run, _ = original()
    reserve(run, "first", replacement="alternate")
    run.metadata["plan_revision"]["version"] = 1
    reserve(run, "second", version=1, replacement="different")
    run.metadata["plan_revision"]["version"] = 2
    assert_blocked(
        "revision_no_progress", lambda: reserve(run, "third", version=2, replacement="again")
    )
    assert len(run.metadata["plan_revision"]["attempts"]) == 2


def test_cosmetic_output_and_progress_messages_do_not_refill_attempts():
    run, _ = original()
    reserve(run, "first")
    run.steps[0].output["summary"] = "The agent says this is progress"
    run.final_output = {"success": True, "verified": True}
    reserve(run, "second")
    assert_blocked("revision_no_progress", lambda: reserve(run, "third"))


def test_hard_lifetime_ceiling_survives_new_verified_progress(monkeypatch):
    run, _ = original()
    observed = []
    monkeypatch.setattr(
        "app.application.agent_orchestrator.plan_revision.frozen_verified_results",
        lambda _run: copy.deepcopy(observed),
    )
    for index in range(4):
        observed.append({"node_id": f"accepted-{index}", "receipt_digest": str(index) * 64})
        reserve(run, str(index))
    observed.append({"node_id": "another-accepted", "receipt_digest": "f" * 64})
    assert_blocked("revision_attempts_exhausted", lambda: reserve(run, "fifth"))
    assert len(run.metadata["plan_revision"]["attempts"]) == 4


def test_reverification_of_the_same_effect_does_not_reset_no_progress(monkeypatch):
    run, _ = original()
    observed = [{"node_id": "unchanged", "call_id": "same", "output_digest": "a" * 64}]
    monkeypatch.setattr(
        "app.application.agent_orchestrator.plan_revision.frozen_verified_results",
        lambda _run: copy.deepcopy(observed),
    )
    reserve(run, "first")
    observed[0]["receipt_digest"] = "b" * 64
    observed[0]["verification"] = {"verified_at": "later", "recheck_count": 2}
    reserve(run, "second")
    observed[0]["receipt_digest"] = "c" * 64
    assert_blocked("revision_no_progress", lambda: reserve(run, "third"))


@pytest.mark.parametrize("limit", [True, 5, -1, "4", 4.0])
def test_malformed_or_increased_host_limit_is_rejected(limit):
    run, _ = original()
    run.metadata["plan_revision"] = {"limits": {"max_attempts": limit}}
    assert_blocked("revision_state_invalid", lambda: reserve(run, "first"))


def test_stale_plan_version_does_not_consume_or_override_current_progress():
    run, _ = original()
    run.metadata["plan_revision"] = {"version": 2, "history": [{"version": 2}]}
    before = copy.deepcopy(run.to_dict())
    assert_blocked("revision_conflict", lambda: reserve(run, "first", version=1))
    assert run.to_dict() == before


@pytest.mark.parametrize("status", ["completed", "cancelled", "paused", "rejected"])
def test_ended_or_paused_run_cannot_reserve_a_new_revision(status):
    run, _ = original()
    run.status = status
    assert_blocked("revision_run_inactive", lambda: reserve(run, "first"))
    assert "plan_revision" not in run.metadata


def test_renamed_graph_and_changed_description_do_not_create_a_new_strategy():
    run, plan = original()
    renamed = copy.deepcopy(plan)
    renamed.plan_id = "new-label"
    for node in renamed.nodes:
        node.node_id = "new-" + node.node_id
        node.description = "Newly described plan"
        node.depends_on = ["new-" + dependency for dependency in node.depends_on]
    assert_blocked(
        "revision_duplicate_plan", lambda: validate_redecomposition_candidate(run, renamed)
    )


def test_real_alternative_is_allowed_but_a_return_to_an_older_plan_is_not():
    from app.application.agent_orchestrator.plan_revision import plan_fingerprint

    run, plan = original()
    changed = copy.deepcopy(plan)
    changed.nodes[0].tool_id = "alternate_reader"
    fingerprint = validate_redecomposition_candidate(run, changed)
    run.metadata["plan_revision"] = {
        "version": 1,
        "history": [
            {"version": 1, "fingerprint": fingerprint, "base_fingerprint": plan_fingerprint(plan)}
        ],
    }
    run.metadata["plan"] = plan_to_dict(changed)
    assert_blocked("revision_duplicate_plan", lambda: validate_redecomposition_candidate(run, plan))


def test_estimate_cannot_spend_reserved_parent_budget():
    run, plan = original()
    changed = copy.deepcopy(plan)
    changed.nodes[0].tool_id = "alternate_reader"
    run.metadata.update(ai_cost_budget_units=10, ai_cost_units_total=7, reserved_cost_units=2)
    assert_blocked(
        "ai_cost_budget_exceeded",
        lambda: validate_redecomposition_candidate(run, changed, estimated_cost_units=2),
    )
    assert validate_redecomposition_candidate(run, changed, estimated_cost_units=1)
    assert run.metadata["ai_cost_budget_units"] == 10
    assert run.metadata["ai_cost_units_total"] == 7


def test_time_budget_stays_on_original_native_run(monkeypatch):
    run, plan = original()
    plan.nodes[0].tool_id = "alternate_reader"
    run.metadata["xiaox_runtime"] = {"execution_deadline_at": 110.0, "deadline_at": 150.0}
    monkeypatch.setattr(
        "app.application.agent_orchestrator.redecomposition.time.time", lambda: 100.0
    )
    assert_blocked(
        "runtime_budget_exhausted",
        lambda: validate_redecomposition_candidate(run, plan, estimated_duration_ms=10000),
    )
    assert validate_redecomposition_candidate(run, plan, estimated_duration_ms=9000)
    assert run.metadata["xiaox_runtime"]["deadline_at"] == 150


@pytest.mark.parametrize("estimate", [-1, True, "1", 1.5])
def test_invalid_estimate_never_weakens_the_budget(estimate):
    run, plan = original()
    assert_blocked(
        "revision_estimate_invalid",
        lambda: validate_redecomposition_candidate(run, plan, estimated_cost_units=estimate),
    )


def test_failure_context_contains_causal_scope_and_no_authority_grant():
    run, _ = original()
    context = build_redecomposition_context(run)
    assert context["run_id"] == run.run_id
    assert context["parent_run_id"] == "native-parent"
    assert context["original_goal"] == run.message
    assert context["failures"][0]["strategy"] == "redecompose"
    assert context["impact"]["affected_node_ids"] == ["dependent", "failed"]
    assert context["impact"]["independent_node_ids"] == ["independent"]
    assert context["verified_results"] == []
    assert context["decision_owner"] == "original_native_runtime"
    assert "permissions" not in context and "approved" not in context
    assert context["capability_discovery"] == ["capability_search", "capability_describe"]
    assert context["active_plan"]["nodes"][0]["params"] == {"sheet": "one"}
    assert "metadata" not in context["active_plan"]


def test_unknown_side_effect_context_requires_reconciliation():
    run, _ = original()
    run.steps[0].output = {"outcome": "unknown", "reconciliation_required": True}
    context = build_redecomposition_context(run)
    assert context["failures"][0]["strategy"] == "reconcile"
    assert context["failures"][0]["outcome"] == "unknown"


def test_learning_projection_preserves_lineage_without_policy_promotion():
    run, _ = original()
    assert recovery_learning_metadata(run) == {}
    reserve(run, "first")
    projected = recovery_learning_metadata(run)
    assert projected["recovery_attempt_count"] == 1
    assert projected["recovery_plan_version"] == 0
    assert len(projected["recovery_lineage_sha256"]) == 64
    assert projected["recovery_policy_promotion"] == "independent_evaluation_required"


def test_native_instructions_keep_redecision_with_original_host_tools():
    from app.application.agent_runtime.instructions import goal_instructions

    prompt = goal_instructions("system")
    assert "task_recovery_context" in prompt
    assert "revise_task_plan" in prompt
    assert "不创建新任务绕过上限" in prompt


def test_only_committed_recovery_lineage_can_enter_existing_memory(monkeypatch):
    from app.application.agent_orchestrator.run_knowledge import RunKnowledge
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from tests.test_application.test_verified_result_feedback import verified_run

    run = verified_run(monkeypatch)
    calls = []
    monkeypatch.setattr(
        "app.application.agent_runtime.pipeline.agent_runtime_hooks_enabled", lambda: True
    )
    monkeypatch.setattr(
        "app.application.agent_runtime.pipeline.remember_run_outcome",
        lambda **kw: calls.append(kw) or True,
    )
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    # Even unchanged final output and verified receipts cannot authorize a new
    # uncommitted strategy history to contaminate later recovery decisions.
    run.metadata["plan_revision"] = {
        "version": 1,
        "history": [{"version": 1, "reason": "different tool"}],
    }
    RunKnowledge(repository).remember_run_outcome_for(run)
    assert calls == []
    assert run.events[-1].data["reason"] == "terminal_receipt_not_committed"
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    RunKnowledge(repository).remember_run_outcome_for(run)
    assert len(calls) == 1
    metadata = calls[0]["metadata"]
    assert metadata["recovery_plan_version"] == 1
    assert metadata["recovery_policy_promotion"] == "independent_evaluation_required"
    assert "different tool" in metadata["recovery_strategy_history"]


def recovered_run(monkeypatch):
    from tests.test_application.test_verified_result_feedback import verified_run

    run = verified_run(monkeypatch)
    run.metadata["plan_revision"] = {
        "version": 1,
        "history": [
            {
                "version": 1,
                "proposal": {"replacements": {"old": [run.steps[0].node_id]}},
                "local_failure": {
                    "failures": [{"error_code": "capability_unavailable"}],
                    "preserved_results": [],
                },
            }
        ],
    }
    return run


def test_real_local_recovery_only_creates_a_candidate_not_a_release(monkeypatch):
    from app.application.agent_orchestrator.run_knowledge import RunKnowledge
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    run = recovered_run(monkeypatch)
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    published = []
    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_runtime.publish_neuro_event_runtime",
        lambda *args: published.append(args) or True,
    )
    knowledge = RunKnowledge(repository)
    knowledge._propose_recovery_learning(run)
    knowledge._propose_recovery_learning(run)
    assert len(published) == 1
    event, payload, domain = published[0]
    assert (event, payload["action"], domain) == ("evolution.reflect", "propose", "ai_service")
    candidate = payload["proposal"]
    assert candidate["source"]["verified_replacement_call_ids"] == [run.tool_calls[0].call_id]
    assert candidate["source"]["observed_outcome"] == "verified_local_effect"
    assert candidate["acceptance"] == "BLOCKED"
    assert candidate["blocked_reason"] == "independent_holdout_and_release_authority_required"
    assert candidate["automatically_applied"] is False
    assert run.metadata["recovery_learning"]["queued"] is True


@pytest.mark.parametrize("committed", [False, True])
def test_recovery_observation_activates_without_optional_memory_flag(monkeypatch, committed):
    from app.application.agent_orchestrator.run_knowledge import RunKnowledge
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    monkeypatch.delenv("XCAGI_AGENT_RUNTIME_HOOKS", raising=False)
    run = recovered_run(monkeypatch)
    repository = InMemoryAgentRunRepository()
    if committed:
        repository.save(run)
    published, memories = [], []
    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_runtime.publish_neuro_event_runtime",
        lambda *args: published.append(args) or True,
    )
    monkeypatch.setattr(
        "app.application.agent_runtime.pipeline.remember_run_outcome",
        lambda **kwargs: memories.append(kwargs) or True,
    )
    knowledge = RunKnowledge(repository)
    knowledge.remember_run_outcome_for(run)
    assert memories == []
    assert len(published) == int(committed)
    if committed:
        assert run.metadata["recovery_learning"]["queued"] is True
        assert run.metadata["recovery_learning"]["automatically_applied"] is False
        repository.save(run)
        knowledge.remember_run_outcome_for(repository.get(run.run_id))
        assert len(published) == 1


def test_an_old_preserved_success_is_not_a_new_recovery_result(monkeypatch):
    run = recovered_run(monkeypatch)
    run.metadata["plan_revision"]["history"][0]["local_failure"]["preserved_results"] = [
        {"call_id": run.tool_calls[0].call_id}
    ]
    assert_blocked("recovery_effect_unverified", lambda: recovery_learning_candidate(run))


def test_spoofed_holdout_and_approval_flags_do_not_promote_a_candidate(monkeypatch):
    run = recovered_run(monkeypatch)
    run.metadata.update(
        recovery_evaluation={"holdout_passed": True, "score": 1.0, "approved": True},
        active_recovery_policy="self-approved",
    )
    candidate = recovery_learning_candidate(run)
    assert candidate["acceptance"] == "BLOCKED"
    assert candidate["automatically_applied"] is False
    assert "score" not in candidate


def test_tampered_independent_evidence_cannot_become_a_learning_sample(monkeypatch):
    run = recovered_run(monkeypatch)
    run.tool_calls[0].metadata["verification"]["checks"][0]["evidence"]["row_id"] = 9876
    assert_blocked("recovery_effect_unverified", lambda: recovery_learning_candidate(run))


def test_publisher_reads_original_ledger_instead_of_caller_success(monkeypatch):
    from app.application.agent_orchestrator.run_knowledge import RunKnowledge
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    source = recovered_run(monkeypatch)
    source.status = "running"
    repository = InMemoryAgentRunRepository()
    repository.save(source)
    forged = copy.deepcopy(source)
    forged.status = "completed"
    published = []
    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_runtime.publish_neuro_event_runtime",
        lambda *args: published.append(args) or True,
    )
    RunKnowledge(repository)._propose_recovery_learning(forged)
    assert published == []
    assert forged.metadata["recovery_learning"]["blocked_reason"] == "recovery_outcome_pending"


def test_unavailable_neurobus_leaves_a_candidate_pending_without_activation(monkeypatch):
    from app.application.agent_orchestrator.run_knowledge import RunKnowledge
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    run = recovered_run(monkeypatch)
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_runtime.publish_neuro_event_runtime", lambda *args: False
    )
    RunKnowledge(repository)._propose_recovery_learning(run)
    assert run.metadata["recovery_learning"]["delivery_status"] == "neurobus_unavailable"
    assert run.metadata["recovery_learning"]["acceptance"] == "BLOCKED"
    assert run.metadata["recovery_learning"]["automatically_applied"] is False
