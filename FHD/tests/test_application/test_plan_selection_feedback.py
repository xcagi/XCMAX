"""Selected-plan feedback binds real receipts and cannot authorize a policy."""

from __future__ import annotations

import copy

import pytest

from app.application.agent_orchestrator.plan_revision import goal_digest
from app.application.agent_orchestrator.plan_selection_feedback import (
    SelectionFeedbackBlocked,
    calibrate_selection_outcomes,
    compare_selection_cohorts,
    goal_comparison_digest,
    propose_selection_learning,
    selection_history,
    selection_learning_candidate,
    selection_learning_metadata,
    selection_outcome,
)
from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract, canonical_digest
from tests.fixtures.result_verification import _passed, _receipt


def selected_run(monkeypatch, *, case_id="case-1", policy="policy-1", parent_message="Create A"):
    run, step, call, context = _receipt(output={"success": True, "id": 1})
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **kwargs: (
            _passed()
            if kwargs["call"].action == "create"
            else {"status": "inconclusive", "code": "result_verifier_unavailable", "checks": []}
        ),
    )
    assert verify_step_result(run=run, step=step, call=call, context=context)["accepted"]
    run.status = "completed"
    call.cost_units = 12
    call.started_at, call.finished_at = "2026-11-30T00:00:00+00:00", "2026-11-30T00:00:02+00:00"
    proposal = {"replacements": {"old": [step.node_id]}, "nodes": [{"node_id": step.node_id}]}
    run.metadata["plan_revision"] = {
        "version": 1,
        "history": [
            {"version": 1, "proposal": proposal, "local_failure": {"preserved_results": []}}
        ],
    }
    parent = AgentRun(
        user_id=run.user_id,
        message=parent_message,
        metadata={"runtime_context": copy.deepcopy(context)},
    )
    original_goal = build_goal_contract(parent)
    run.metadata["runtime_context"]["parent_run_id"] = parent.run_id
    run.metadata["plan_selection"] = {
        "schema": "plan_selection.v1",
        "run_id": run.run_id,
        "owner_id": "9",
        "tenant_id": "7",
        "mod_id": "",
        "decision_id": canonical_digest([run.run_id, "decision"]),
        "context_digest": canonical_digest(context),
        "candidate_set_digest": canonical_digest(["first", "second"]),
        "parent_run_id": parent.run_id,
        "original_goal_contract": original_goal,
        "original_goal_digest": original_goal["digest"],
        "goal_comparison_digest": goal_comparison_digest(original_goal),
        "child_goal_digest": goal_digest(run),
        "activated_version": 1,
        "plan_version": 0,
        "selected_candidate_id": "second",
        "candidate_set": {"candidates": [{"candidate_id": "second", "strategy": "serial"}]},
        "selected_revision_digest": canonical_digest(proposal),
        "baseline_call_ids": [],
        "policy_version": policy,
        "activated_at": "2026-11-30T00:00:00+00:00",
        "evaluation_context": {
            "case_id": case_id,
            "model_version": "model-1",
            "environment_version": "env-1",
            "budget_digest": "budget-1",
            "judge_version": "judge-1",
            "dataset_digest": "dataset-1",
        },
        "evaluations": [
            {"candidate_id": "first"},
            {
                "candidate_id": "second",
                "fingerprint": canonical_digest("selected-full-plan"),
                "predictions": {
                    "success_probability": {
                        "value": 0.8,
                        "source": "model",
                        "scope": "verified_selected_revision_effects",
                    },
                    "cost_units": {
                        "value": 10,
                        "source": "host",
                        "scope": "selected_revision_tool_calls",
                    },
                    "duration_ms": {
                        "value": 3000,
                        "source": "historical",
                        "scope": "selected_revision_call_makespan",
                    },
                },
            },
        ],
    }
    state = run.metadata["plan_selection"]
    state["forecasts"] = {"second": state["evaluations"][1].pop("predictions")}
    seal(run)
    return run


def seal(run):
    state = run.metadata["plan_selection"]
    state["record_digest"] = canonical_digest(
        {key: value for key, value in state.items() if key != "record_digest"}
    )


def failed_run(monkeypatch, **kwargs):
    run = selected_run(monkeypatch, **kwargs)
    call, step = run.tool_calls[0], run.steps[0]
    run.status, call.status, step.status = "failed", "failed", "failed"
    call.output = {
        "success": False,
        "error_code": "resource_unavailable",
        "execution": {"outcome": "not_executed", "committed": False},
    }
    step.output = copy.deepcopy(call.output)
    bind_execution_receipt(call)
    return run


def with_read_prefix(run):
    step = AgentStep(
        node_id="inspect",
        tool_id="custom_business",
        action="query",
        status="completed",
        attempt_count=1,
        output={"success": True, "data": []},
    )
    call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id=step.tool_id,
        action=step.action,
        status="completed",
        output=copy.deepcopy(step.output),
        metadata={"attempt_count": 1},
    )
    run.steps.insert(0, step)
    run.tool_calls.insert(0, call)
    spec = ToolActionSpecV2(
        tool_id=step.tool_id,
        action=step.action,
        read_only=True,
        output_schema={
            "type": "object",
            "required": ["success"],
            "properties": {"success": {"type": "boolean"}},
        },
    )
    context = run.metadata["runtime_context"]
    freeze_verification_contract(run, step, call, spec, context)
    bind_execution_receipt(call)
    assert (
        verify_step_result(run=run, step=step, call=call, context=context)["status"]
        == "not_required"
    )
    proposal = run.metadata["plan_revision"]["history"][-1]["proposal"]
    proposal["replacements"]["old"].insert(0, step.node_id)
    proposal["nodes"].insert(0, {"node_id": step.node_id})
    run.metadata["plan_selection"]["selected_revision_digest"] = canonical_digest(proposal)
    seal(run)
    return call


def test_outcome_recomputes_new_verified_effect_and_predictive_errors(monkeypatch):
    run = selected_run(monkeypatch)
    before = copy.deepcopy(run.to_dict())
    row = selection_outcome(run)
    assert row["success"] is True
    assert row["selected_strategy"] == "serial"
    assert row["plan_fingerprint"] == canonical_digest("selected-full-plan")
    assert row["original_goal_completion"] == "unknown"
    assert row["verified_call_ids"] == [run.tool_calls[0].call_id]
    assert row["cost_units"] == 12
    assert row["duration_ms"] == 2000
    assert row["cost_error_units"] == 2
    assert row["duration_error_ms"] == -1000
    assert row["brier_score"] == pytest.approx(0.04)
    assert run.to_dict() == before


@pytest.mark.parametrize("state", ["queued", "running", "waiting_user", "cancelled", "blocked"])
def test_wait_and_cancellation_are_unlabeled(monkeypatch, state):
    run = selected_run(monkeypatch)
    run.status = state
    row = selection_outcome(run)
    assert row["success"] is None
    assert row["brier_score"] is None
    assert row["blocked_reason"] == "selection_outcome_pending"


def test_unknown_effect_is_not_a_failure_label(monkeypatch):
    run = failed_run(monkeypatch)
    run.tool_calls[0].output["outcome_unknown"] = True
    row = selection_outcome(run)
    assert row["success"] is None
    assert row["cost_units"] is None
    assert row["brier_score"] is None
    assert row["blocked_reason"] == "selection_outcome_unknown"


def test_definite_no_effect_failure_has_a_bound_negative_label(monkeypatch):
    run = failed_run(monkeypatch)
    row = selection_outcome(run)
    assert row["success"] is False
    assert row["brier_score"] == pytest.approx(0.64)
    run.tool_calls[0].params["name"] = "another-entity"
    assert selection_outcome(run)["success"] is None


def test_historical_failed_attempt_does_not_override_current_selected_effect(monkeypatch):
    run = selected_run(monkeypatch)
    historical = copy.deepcopy(run.tool_calls[0])
    historical.call_id += "-old-failure"
    historical.status = "failed"
    historical.output = {
        "success": False,
        "execution": {"outcome": "not_executed", "committed": False},
    }
    historical.metadata["verification_contract"]["call_id"] = historical.call_id
    contract = historical.metadata["verification_contract"]
    contract["contract_sha256"] = canonical_digest(
        {key: value for key, value in contract.items() if key != "contract_sha256"}
    )
    bind_execution_receipt(historical)
    run.tool_calls.insert(0, historical)
    run.status = "failed"  # A retained/downstream obligation failed after the new effect.
    result = selection_outcome(run)
    assert result["success"] is None
    assert result["verified_call_ids"] == [run.tool_calls[-1].call_id]
    run.status = "completed"
    assert selection_outcome(run)["success"] is True


def test_noncurrent_or_superseded_failed_step_is_not_a_negative_training_label(monkeypatch):
    run = failed_run(monkeypatch)
    run.metadata["plan_revision"]["superseded_step_ids"] = [run.steps[0].step_id]
    assert selection_outcome(run)["success"] is None
    run.metadata["plan_revision"].pop("superseded_step_ids")
    run.steps[0].status = "completed"
    assert selection_outcome(run)["success"] is None


def test_verified_new_write_can_have_a_bound_read_only_prefix(monkeypatch):
    run = selected_run(monkeypatch)
    read = with_read_prefix(run)
    row = selection_outcome(run)
    assert row["success"] is True
    assert row["verified_call_ids"] == [run.tool_calls[-1].call_id]
    assert row["contract_verified_read_call_ids"] == [read.call_id]
    assert row["original_goal_completion"] == "unknown"


@pytest.mark.parametrize("tamper", ["params", "write_class", "unknown", "latest"])
def test_read_prefix_requires_its_latest_original_effect_free_contract(monkeypatch, tamper):
    run = selected_run(monkeypatch)
    read = with_read_prefix(run)
    if tamper == "params":
        read.params["other"] = "request"
    elif tamper == "write_class":
        read.metadata["verification_contract"]["read_only"] = False
    elif tamper == "unknown":
        read.output["outcome_unknown"] = True
    else:
        later = copy.deepcopy(read)
        later.call_id += "-unverified"
        later.metadata.pop("verification", None)
        run.tool_calls.append(later)
    assert selection_outcome(run)["success"] is None


def test_schema_only_read_plan_does_not_become_independently_verified_success(monkeypatch):
    run = selected_run(monkeypatch)
    read = with_read_prefix(run)
    run.steps = [run.steps[0]]
    run.tool_calls = [read]
    proposal = run.metadata["plan_revision"]["history"][-1]["proposal"]
    proposal["replacements"] = {"old": ["inspect"]}
    proposal["nodes"] = [{"node_id": "inspect"}]
    run.metadata["plan_selection"]["selected_revision_digest"] = canonical_digest(proposal)
    seal(run)
    row = selection_outcome(run)
    assert row["success"] is None
    assert row["verified_call_ids"] == []
    assert row["contract_verified_read_call_ids"] == [read.call_id]


@pytest.mark.parametrize("preserved", ["baseline", "history"])
def test_old_preserved_success_cannot_teach_new_strategy_success(monkeypatch, preserved):
    run = selected_run(monkeypatch)
    identity = run.tool_calls[0].call_id
    if preserved == "baseline":
        run.metadata["plan_selection"]["baseline_call_ids"] = [identity]
    else:
        run.metadata["plan_revision"]["history"][0]["local_failure"]["preserved_results"] = [
            {"call_id": identity}
        ]
    seal(run)
    row = selection_outcome(run)
    assert row["success"] is None
    assert row["verified_call_ids"] == []
    assert row["blocked_reason"] == "selection_new_effect_missing"


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("owner_id", "other", "selection_scope_changed"),
        ("tenant_id", "other", "selection_scope_changed"),
        ("mod_id", "other", "selection_scope_changed"),
        ("run_id", "other", "selection_goal_changed"),
        ("child_goal_digest", "other", "selection_goal_changed"),
        ("activated_version", 2, "selection_version_changed"),
        ("activated_version", True, "selection_version_changed"),
        ("selected_revision_digest", "other", "selection_version_changed"),
        ("selected_candidate_id", "missing", "selection_evaluation_ambiguous"),
        ("baseline_call_ids", None, "selection_baseline_missing"),
    ],
)
def test_scope_goal_version_and_decision_binding_are_fail_closed(monkeypatch, field, value, code):
    run = selected_run(monkeypatch)
    run.metadata["plan_selection"][field] = value
    seal(run)
    with pytest.raises(SelectionFeedbackBlocked, match=code):
        selection_outcome(run)


def test_changed_verification_and_duplicate_receipts_are_not_training_evidence(monkeypatch):
    run = selected_run(monkeypatch)
    run.tool_calls[0].metadata["verification"]["checks"][0]["evidence"]["row_id"] = 999
    assert selection_outcome(run)["success"] is None
    run.tool_calls.append(copy.deepcopy(run.tool_calls[0]))
    with pytest.raises(SelectionFeedbackBlocked, match="selection_duplicate_receipts"):
        selection_outcome(run)


@pytest.mark.parametrize("value", [True, -1, 2])
def test_invalid_probability_is_unknown_and_does_not_affect_outcome(monkeypatch, value):
    run = selected_run(monkeypatch)
    run.metadata["plan_selection"]["forecasts"]["second"]["success_probability"]["value"] = value
    seal(run)
    row = selection_outcome(run)
    assert row["success"] is True
    assert row["brier_score"] is None


def test_changed_frozen_record_and_nonfinite_record_are_rejected(monkeypatch):
    run = selected_run(monkeypatch)
    run.metadata["plan_selection"]["policy_version"] = "changed"
    with pytest.raises(SelectionFeedbackBlocked, match="selection_record_changed"):
        selection_outcome(run)
    run.metadata["plan_selection"]["forecasts"]["second"]["cost_units"]["value"] = float("nan")
    with pytest.raises(SelectionFeedbackBlocked, match="selection_record_invalid"):
        selection_outcome(run)


def test_prediction_for_different_scope_is_not_compared_to_local_effects(monkeypatch):
    run = selected_run(monkeypatch)
    predictions = run.metadata["plan_selection"]["forecasts"]["second"]
    predictions["success_probability"]["scope"] = "whole_parent_goal"
    predictions["cost_units"]["scope"] = "all_model_and_tool_costs"
    seal(run)
    row = selection_outcome(run)
    assert row["brier_score"] is None
    assert row["cost_error_units"] is None


def test_missing_call_timestamps_do_not_invent_elapsed_time(monkeypatch):
    run = selected_run(monkeypatch)
    run.tool_calls[0].finished_at = ""
    assert selection_outcome(run)["duration_ms"] is None
    run.tool_calls[0].finished_at = "2020-01-01T00:00:00+00:00"
    assert selection_outcome(run)["duration_ms"] is None


def test_calibration_deduplicates_and_preserves_unknown_denominator(monkeypatch):
    good = selection_outcome(selected_run(monkeypatch))
    bad = selection_outcome(failed_run(monkeypatch))
    pending = selected_run(monkeypatch)
    pending.status = "running"
    pending = selection_outcome(pending)
    report = calibrate_selection_outcomes([good, bad, pending, good])
    assert (report["observations"], report["labeled"], report["unknown"]) == (3, 2, 1)
    assert report["success_rate"] == 0.5
    assert report["brier_score"] == pytest.approx(0.34)
    assert report["policy_updated"] is False
    assert report["bins"][0]["count"] == 2
    assert calibrate_selection_outcomes([])["success_rate"] is None


@pytest.mark.parametrize("identity", [None, "", True, 1])
def test_calibration_requires_a_real_decision_identity(monkeypatch, identity):
    row = selection_outcome(selected_run(monkeypatch))
    row["decision_id"] = identity
    row["observation_id"] = canonical_digest(
        {key: value for key, value in row.items() if key != "observation_id"}
    )
    with pytest.raises(SelectionFeedbackBlocked, match="selection_observation_identity_missing"):
        calibrate_selection_outcomes([row])


def test_calibration_rejects_changed_or_conflicting_observations(monkeypatch):
    first = selection_outcome(selected_run(monkeypatch))
    changed = {**first, "success": False}
    with pytest.raises(SelectionFeedbackBlocked, match="selection_observation_changed"):
        calibrate_selection_outcomes([changed])
    changed["observation_id"] = canonical_digest(
        {k: v for k, v in changed.items() if k != "observation_id"}
    )
    with pytest.raises(SelectionFeedbackBlocked, match="selection_conflicting_observation"):
        calibrate_selection_outcomes([first, changed])


def test_history_limits_the_original_sql_owner_window_before_filtering(monkeypatch):
    reference = selected_run(monkeypatch)
    good, changed = selected_run(monkeypatch), selected_run(monkeypatch)
    changed.metadata["plan_selection"]["evaluation_context"]["environment_version"] = "different"
    seal(changed)
    repository = InMemoryAgentRunRepository()
    for run in (reference, good, changed):
        repository.save(run)
    original, calls = repository.list_recent, []

    def tracked(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(repository, "list_recent", tracked)
    report = selection_history(repository, reference, limit=3)
    assert calls == [{"user_id": reference.user_id, "limit": 3}]
    assert [row["run_id"] for row in report["outcomes"]] == [good.run_id]
    assert report["calibration"]["labeled"] == 1
    with pytest.raises(SelectionFeedbackBlocked, match="selection_history_limit_invalid"):
        selection_history(repository, reference, limit=33)
    reference.metadata["plan_selection"]["evaluation_context"].pop("judge_version")
    assert selection_history(repository, reference)["status"] == "BLOCKED"


def test_paired_cohorts_read_original_sql_and_do_not_authorize_release(monkeypatch):
    old, new = failed_run(monkeypatch, policy="old"), selected_run(monkeypatch, policy="new")
    assert (
        old.metadata["plan_selection"]["original_goal_digest"]
        != new.metadata["plan_selection"]["original_goal_digest"]
    )
    assert (
        old.metadata["plan_selection"]["goal_comparison_digest"]
        == new.metadata["plan_selection"]["goal_comparison_digest"]
    )
    repository = InMemoryAgentRunRepository()
    repository.save(old)
    repository.save(new)
    result = compare_selection_cohorts(
        repository, new, baseline_run_ids=[old.run_id], candidate_run_ids=[new.run_id]
    )
    assert result["success_rate_delta"] == 1
    assert result["labeled_pairs"] == 1
    assert result["release_authorized"] is False
    assert result["production_acceptance"] is False
    assert result["causal_improvement_proven"] is False
    pending = selected_run(monkeypatch, policy="new")
    pending.status = "running"
    repository.save(pending)
    result = compare_selection_cohorts(
        repository, pending, baseline_run_ids=[old.run_id], candidate_run_ids=[pending.run_id]
    )
    assert result["success_rate_delta"] is None
    assert result["status"] == "incomplete"


def test_changed_original_request_cannot_enter_a_matching_case_cohort(monkeypatch):
    old, new = selected_run(monkeypatch), selected_run(monkeypatch, parent_message="Delete A")
    repository = InMemoryAgentRunRepository()
    repository.save(old)
    repository.save(new)
    with pytest.raises(SelectionFeedbackBlocked, match="selection_cohort_context_changed"):
        compare_selection_cohorts(
            repository, new, baseline_run_ids=[old.run_id], candidate_run_ids=[new.run_id]
        )
    assert selection_history(repository, new)["outcomes"] == []


@pytest.mark.parametrize(
    "field",
    [
        "owner_id",
        "tenant_id",
        "mod_id",
        "workspace_id",
        "employee_id",
        "allowed_actions",
        "constraints",
        "entity_binding_digest",
    ],
)
def test_goal_comparison_preserves_authority_and_business_scope(monkeypatch, field):
    run = selected_run(monkeypatch)
    original = run.metadata["plan_selection"]["original_goal_contract"]
    changed = copy.deepcopy(original)
    changed["scope"][field] = "changed"
    changed["digest"] = canonical_digest(
        {key: value for key, value in changed.items() if key != "digest"}
    )
    assert goal_comparison_digest(original) != goal_comparison_digest(changed)


def test_goal_comparison_discards_only_instance_identity_and_keeps_entire_request(monkeypatch):
    run = selected_run(monkeypatch)
    original = run.metadata["plan_selection"]["original_goal_contract"]
    changed = copy.deepcopy(original)
    for field in (
        "run_id",
        "parent_run_id",
        "parent_task_id",
        "root_run_id",
        "session_id",
        "conversation_id",
    ):
        changed["scope"][field] = "another-instance"
    changed["digest"] = canonical_digest(
        {key: value for key, value in changed.items() if key != "digest"}
    )
    assert original["digest"] != changed["digest"]
    assert goal_comparison_digest(original) == goal_comparison_digest(changed)
    changed["request"]["attachments"] = [{"sha256": "another-source"}]
    changed["digest"] = canonical_digest(
        {key: value for key, value in changed.items() if key != "digest"}
    )
    assert goal_comparison_digest(original) != goal_comparison_digest(changed)


def test_self_reported_matching_goal_digest_cannot_override_frozen_original(monkeypatch):
    run = selected_run(monkeypatch)
    run.metadata["plan_selection"]["goal_comparison_digest"] = canonical_digest("forged")
    seal(run)
    with pytest.raises(SelectionFeedbackBlocked, match="selection_parent_goal_changed"):
        selection_outcome(run)


def test_natural_task_history_does_not_require_a_fictional_holdout_dataset(monkeypatch):
    reference, previous = selected_run(monkeypatch), selected_run(monkeypatch)
    for run in (reference, previous):
        run.metadata["plan_selection"]["evaluation_context"].update(
            dataset_digest=None, case_id=None
        )
        seal(run)
    repository = InMemoryAgentRunRepository()
    repository.save(previous)
    repository.save(reference)
    assert selection_history(repository, reference)["calibration"]["labeled"] == 1
    with pytest.raises(SelectionFeedbackBlocked, match="selection_cohort_context_incomplete"):
        compare_selection_cohorts(
            repository,
            reference,
            baseline_run_ids=[previous.run_id],
            candidate_run_ids=[reference.run_id],
        )


@pytest.mark.parametrize(
    "key",
    ["model_version", "environment_version", "budget_digest", "judge_version", "dataset_digest"],
)
def test_mismatched_frozen_cohort_context_is_blocked(monkeypatch, key):
    old, new = selected_run(monkeypatch), selected_run(monkeypatch)
    new.metadata["plan_selection"]["evaluation_context"][key] = "mismatch"
    seal(new)
    repository = InMemoryAgentRunRepository()
    repository.save(old)
    repository.save(new)
    with pytest.raises(SelectionFeedbackBlocked, match="selection_cohort_context_changed"):
        compare_selection_cohorts(
            repository, new, baseline_run_ids=[old.run_id], candidate_run_ids=[new.run_id]
        )


def test_missing_duplicate_and_cross_scope_cohorts_are_blocked(monkeypatch):
    old, new = selected_run(monkeypatch), selected_run(monkeypatch)
    repository = InMemoryAgentRunRepository()
    repository.save(old)
    repository.save(new)
    with pytest.raises(SelectionFeedbackBlocked, match="selection_cohort_invalid"):
        compare_selection_cohorts(
            repository,
            new,
            baseline_run_ids=[old.run_id, old.run_id],
            candidate_run_ids=[new.run_id],
        )
    with pytest.raises(SelectionFeedbackBlocked, match="selection_cohort_cases_changed"):
        compare_selection_cohorts(
            repository, new, baseline_run_ids=[old.run_id], candidate_run_ids=[old.run_id]
        )
    foreign = selected_run(monkeypatch)
    foreign.user_id = "other-owner"
    repository.save(foreign)
    with pytest.raises(SelectionFeedbackBlocked, match="selection_cohort_scope_changed"):
        compare_selection_cohorts(
            repository, new, baseline_run_ids=[foreign.run_id], candidate_run_ids=[new.run_id]
        )


def test_learning_candidate_ignores_forged_approval_and_keeps_original_governance(monkeypatch):
    run = selected_run(monkeypatch)
    run.metadata["plan_selection"].update(approved=True, holdout_passed=True, stage="promoted")
    seal(run)
    proposal = selection_learning_candidate(run)
    assert proposal["stage"] == "proposed"
    assert proposal["acceptance"] == "BLOCKED"
    assert proposal["automatically_applied"] is False
    assert proposal["governance"]["target"] == "soft_constraints"
    assert (
        selection_learning_metadata(run)["selection_policy_promotion"]
        == "independent_evaluation_required"
    )


def test_auto_proposal_uses_committed_receipts_and_deduplicates_acks(monkeypatch):
    run = selected_run(monkeypatch)
    repository, events = InMemoryAgentRunRepository(), []
    repository.save(run)
    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_runtime.publish_neuro_event_runtime",
        lambda *args: events.append(args) or True,
    )
    propose_selection_learning(repository, run)
    propose_selection_learning(repository, run)
    assert len(events) == 1
    event, payload, domain = events[0]
    assert (event, payload["action"], payload["target"], domain) == (
        "evolution.reflect",
        "propose",
        "soft_constraints",
        "ai_service",
    )
    assert run.metadata["selection_learning"]["automatically_applied"] is False
    repository.save(run)
    propose_selection_learning(repository, repository.get(run.run_id))
    assert len(events) == 1


def test_uncommitted_success_and_changed_selection_do_not_publish(monkeypatch):
    run = selected_run(monkeypatch)
    stored = copy.deepcopy(run)
    stored.status = "running"
    repository, events = InMemoryAgentRunRepository(), []
    repository.save(stored)
    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_runtime.publish_neuro_event_runtime",
        lambda *args: events.append(args) or True,
    )
    propose_selection_learning(repository, run)
    assert run.metadata["selection_learning"]["blocked_reason"] == "selection_outcome_pending"
    stored.status = "completed"
    repository.save(stored)
    run.metadata["plan_selection"]["policy_version"] = "uncommitted"
    propose_selection_learning(repository, run)
    assert run.metadata["selection_learning"]["blocked_reason"] == "selection_source_changed"
    assert events == []


def test_bus_unavailable_preserves_retryable_observation_without_training(monkeypatch):
    run, repository = selected_run(monkeypatch), InMemoryAgentRunRepository()
    repository.save(run)
    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_runtime.publish_neuro_event_runtime", lambda *args: False
    )
    propose_selection_learning(repository, run)
    assert run.metadata["selection_learning"]["delivery_status"] == "neurobus_unavailable"
    assert run.metadata["selection_learning"]["queued"] is False
    assert run.metadata["selection_learning"]["automatically_applied"] is False


def test_runs_without_selection_do_not_enter_the_new_feedback_projection():
    from app.application.agent_orchestrator.run_models import AgentRun

    run = AgentRun(user_id="9", message="ordinary task")
    assert selection_learning_candidate(run) == {}
    assert selection_learning_metadata(run) == {}
    propose_selection_learning(InMemoryAgentRunRepository(), run)
    assert "selection_learning" not in run.metadata
