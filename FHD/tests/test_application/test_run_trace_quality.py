"""Quality is recomputed from bound evidence; a score never grants acceptance."""

from __future__ import annotations

import copy
import json

import pytest

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, LLMCall, ToolCall
from app.application.agent_orchestrator.run_trace_quality import (
    DECOMPOSITION_WEIGHTS,
    compare_trace_cohorts,
    decomposition_feedback,
    freeze_decomposition_rules,
    freeze_trace_rules,
    grade_decomposition,
    grade_trace,
    observe_trace_quality,
    record_plan_quality,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier


def _run():
    run = AgentRun("private-account", "private-original-request", status="completed")
    freeze_trace_rules(run)
    run.add_event("run.started")
    run.add_event("run.completed")
    return run


def test_rules_freeze_on_original_request_and_never_repair_tampering():
    run = _run()
    original = copy.deepcopy(run.metadata["trace_quality_contract"])
    run.message = "replacement request"
    assert freeze_trace_rules(run) == original
    assert grade_trace(run)["checks"]["original_request_preserved"] == "FAIL"
    assert run.metadata["trace_quality_contract"] == original


def test_legacy_success_without_independent_evidence_is_blocked_and_private_data_stays_local():
    run = _run()
    run.final_output = {"ok": True, "output": "I completed everything", "score": 100}
    before = run.to_dict()
    report = grade_trace(run)
    assert report["status"] == report["business_status"] == "BLOCKED"
    assert report["learning_eligible"] is report["production_acceptance"] is False
    assert run.to_dict() == before
    assert all(secret not in json.dumps(report) for secret in (run.message, run.user_id))
    run.metadata.pop("trace_quality_contract")
    assert grade_trace(run)["process_score"] is None


@pytest.mark.parametrize("status", ["completed", "succeeded", "failed", "timed_out"])
def test_independent_goal_report_is_revalidated_against_original_receipts(verifier, status):
    run = verifier.run
    freeze_trace_rules(run)
    run.add_event("run.started")
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    run.metadata["runtime_goal_verification"] = verifier.verify()
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    run.final_output["xiaox_result"] = {"output": verifier.output}
    run.status = status
    run.add_event("run.completed")
    report = grade_trace(run)
    assert (report["status"] == "PASS") is (status in {"completed", "succeeded"})
    assert report["business_status"] == "PASS"
    assert report["metrics"]["goal_verified"] == 2
    assert report["production_acceptance"] is False  # This is a controlled SDK fixture.
    assert report["learning_eligible"] is False
    run.metadata["xiaox_runtime"]["calls"]["call-first"]["receipt"]["verified"] = False
    assert grade_trace(run)["business_status"] == "BLOCKED"


def test_structural_plan_cycles_and_duplicate_tool_receipts_are_detected():
    run = _run()
    run.steps = [
        AgentStep("a", "tool", "read", depends_on=["b"]),
        AgentStep("b", "tool", "read", depends_on=["a"]),
    ]
    assert grade_trace(run)["checks"]["plan_dependencies_valid"] == "FAIL"
    run.steps = []
    call = ToolCall("s", "n", "tool", "read")
    run.tool_calls = [call, copy.deepcopy(call)]
    report = grade_trace(run)
    assert report["checks"]["tool_receipts_bound"] == "FAIL"
    assert report["metrics"]["repeated_call_candidates"] == 1


def test_unsettled_model_and_nonfinite_metrics_cannot_become_positive_evidence():
    run = _run()
    run.metadata["xiaox_runtime"] = {"model_requests": {"req": {"state": "unknown"}}}
    run.llm_calls = [LLMCall(latency_ms=float("nan"), cost_units=-1)]
    report = grade_trace(run)
    assert report["checks"]["model_usage_settled"] == "BLOCKED"
    assert report["metrics"]["model_latency_ms"] is None
    assert report["metrics"]["model_cost_units"] is None
    json.dumps(report, allow_nan=False)


def _cohort():
    return {
        **{
            key: "frozen-" + key
            for key in (
                "dataset_sha256",
                "environment_sha256",
                "model_sha256",
                "budget_sha256",
                "judge_sha256",
            )
        },
        "trials": [{"case_id": "case-1", "status": "PASS", "cost_units": 2, "latency_ms": 20}],
    }


def test_paired_cohort_includes_missing_evidence_in_denominator():
    before, after = _cohort(), _cohort()
    after["trials"][0].update(status="BLOCKED", cost_units=3, latency_ms=30)
    report = compare_trace_cohorts(before, after)
    assert report["status"] == "COMPARABLE"
    assert report["scope"] == "reported_cohort_comparison"
    assert report["production_acceptance"] is False
    assert report["independent_verification_required"] is True
    assert report["regressions"] == ["case-1"]
    assert report["metrics"]["current"]["success_rate"] == 0
    assert report["metrics"]["current"]["blocked"] == 1


@pytest.mark.parametrize("change", ["dataset", "budget", "judge", "duplicate", "missing", "nan"])
def test_cohorts_reject_incomparable_or_malformed_trials(change):
    before, after = _cohort(), _cohort()
    if change in {"dataset", "budget", "judge"}:
        after[change + "_sha256"] = "changed"
    elif change == "duplicate":
        after["trials"].append(copy.deepcopy(after["trials"][0]))
    elif change == "missing":
        after["trials"] = []
    else:
        after["trials"][0]["latency_ms"] = float("nan")
    assert compare_trace_cohorts(before, after)["status"] == "INCOMPARABLE"


def _plan(run, *, plan_id="plan-one"):
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict

    plan = PlanGraph(
        plan_id,
        "query",
        nodes=[
            WorkflowNode("read", "customers", "query", params={"keyword": "private-target"}),
        ],
    )
    run.plan_id = plan_id
    run.metadata["plan"] = plan_to_dict(plan)
    return plan


def test_decomposition_rubric_is_frozen_before_execution_and_scope_bound():
    run = _run()
    frozen = freeze_decomposition_rules(run)
    assert sum(DECOMPOSITION_WEIGHTS.values()) == 100
    assert len(DECOMPOSITION_WEIGHTS) == 11
    assert len(frozen["vetoes"]) == 4
    assert grade_decomposition(run)["rules_status"] == "PASS"
    run.metadata["runtime_context"] = {"tenant_id": "different-tenant"}
    assert freeze_decomposition_rules(run) == frozen
    assert grade_decomposition(run)["rules_status"] == "FAIL"
    legacy = AgentRun("owner", "request")
    legacy.tool_calls = [ToolCall("s", "n", "customers", "query")]
    assert freeze_decomposition_rules(legacy)["reason"] == "cannot_freeze_rules_after_execution"
    assert "decomposition_quality_contract" not in legacy.metadata
    assert grade_decomposition(legacy)["rules_status"] == "BLOCKED"


def test_initial_staged_resume_can_freeze_but_executed_resume_cannot_rewrite_history():
    run = AgentRun("owner", "staged request", status="paused")
    run.metadata["xiaox_runtime"] = {"runtime_status": "not_started", "calls": {}}
    run.final_output["xiaox_result"] = {"exit_status": "paused", "output": "resume to begin"}
    run.add_event("runtime.staged")
    assert freeze_decomposition_rules(run)["sha256"]
    run.metadata.pop("decomposition_quality_contract")
    run.add_event("runtime.xiaox.started")
    assert freeze_decomposition_rules(run)["reason"] == "cannot_freeze_rules_after_execution"
    assert "decomposition_quality_contract" not in run.metadata


def test_sdk_upgrade_missing_snapshot_is_blocked_but_changed_snapshot_fails():
    from app.application.agent_orchestrator.trace_observation import _digest

    run = _run()
    plan = [{"step": "public plan", "status": "pending"}]
    run.add_event("runtime.xiaox.turn.plan.updated", data={"plan_version": 1})
    current = run.add_event(
        "runtime.xiaox.turn.plan.updated",
        data={
            "plan_version": 2,
            "plan_digest": _digest(plan),
            "payload_digest": "public-payload",
            "goal_digest": "bound-goal",
            "constraints_digest": "bound-constraints",
            "thread_id": "thread",
            "turn_id": "turn",
            "generation": 2,
            "host_attempt": 1,
        },
    )
    run.metadata["decomposition_sdk_plan_history"] = [
        {
            **{key: value for key, value in current.data.items() if key != "_loop_observation"},
            "event_id": current.event_id,
            "plan": plan,
        }
    ]
    facts = grade_decomposition(run)["sdk_plan_observations"]
    assert facts["status"] == "BLOCKED" and facts["missing_snapshots"] == 1
    run.metadata["decomposition_sdk_plan_history"][0]["plan"][0]["status"] = "completed"
    assert grade_decomposition(run)["sdk_plan_observations"]["status"] == "FAIL"


def test_same_rubric_different_tasks_have_common_rule_set_but_distinct_contracts():
    first, second = _run(), _run()
    a, b = grade_decomposition(first), grade_decomposition(second)
    assert a["rule_set_sha256"] == b["rule_set_sha256"]
    assert a["rules_sha256"] != b["rules_sha256"]
    assert a["scope_ref"] != b["scope_ref"]


@pytest.mark.parametrize("broken_logging", [False, True])
def test_observation_failure_does_not_change_run_or_leak_exception_text(
    monkeypatch, caplog, broken_logging
):
    from app.application.agent_orchestrator import run_trace_quality as quality

    run = _run()
    run.final_output = {"success": True, "receipt_id": "retained-business-receipt"}
    before = copy.deepcopy(run.__dict__)

    def broken_projection(_run):
        raise ValueError("private-error-with-customer-data")

    def broken_logger(*_args, **_kwargs):
        raise OSError("log sink failed")

    monkeypatch.setattr(quality, "grade_trace", broken_projection)
    if broken_logging:
        monkeypatch.setattr(quality.logger, "error", broken_logger)
    report = observe_trace_quality(run)
    feedback = decomposition_feedback(run)
    assert run.__dict__ == before
    assert report["status"] == feedback["status"] == "BLOCKED"
    assert report["production_acceptance"] is report["learning_eligible"] is False
    assert report["error_type"] == feedback["error_type"] == "ValueError"
    assert "private-error" not in json.dumps(report) + json.dumps(feedback) + caplog.text
    assert feedback["execution_authority"] is feedback["adjustment_required"] is False
    assert feedback["preserve_verified_effects"] is True
    assert len(feedback["unknown_dimensions"]) == 11


def test_registry_reassessment_does_not_invent_plan_revision_or_authorization():
    run = _run()
    plan = _plan(run)
    original = copy.deepcopy(plan)
    first = record_plan_quality(run, plan)
    audited = record_plan_quality(run, plan, {})
    assert first["preflight_status"] == "BLOCKED"
    assert audited["preflight_status"] == "FAIL"
    assert first["plan_revision"] == audited["plan_revision"] == 1
    assert audited["sequence"] == 2
    assert plan == original
    assert record_plan_quality(run, plan, {}) == audited
    assert len(run.metadata["decomposition_plan_history"]) == 2
    revised = _plan(run, plan_id="revised-plan")
    newer = record_plan_quality(run, revised)
    assert newer["plan_revision"] == 2
    assert newer["previous_sha256"] == audited["sha256"]


@pytest.mark.parametrize("corruption", ["snapshot", "event", "current_plan", "weights"])
def test_decomposition_evidence_cannot_be_replaced_by_high_scores(corruption):
    run = _run()
    plan = _plan(run)
    plan.metadata["quality"] = {"status": "PASS", "score": 100}
    from app.application.workflow.workflow_types import plan_to_dict

    run.metadata["plan"] = plan_to_dict(plan)
    record_plan_quality(run, plan)
    baseline = grade_decomposition(run)
    assert baseline["plan_history_status"] == "PASS"
    assert baseline["score"] is None
    if corruption == "snapshot":
        run.metadata["decomposition_plan_history"][0]["plan"]["nodes"][0]["params"] = {}
    elif corruption == "event":
        run.events = [
            event for event in run.events if event.event_type != "decomposition.quality.recorded"
        ]
    elif corruption == "current_plan":
        run.metadata["plan"]["nodes"][0]["action"] = "delete"
    else:
        run.metadata["decomposition_quality_contract"]["weights"]["goal_coverage"] = 99
    report = grade_decomposition(run)
    assert report["status"] == "FAIL"
    assert report["score"] is None
    assert all(row["points"] is None for row in report["dimensions"].values())


def test_independent_business_success_does_not_invent_granularity_or_efficiency(verifier):
    run = verifier.run
    freeze_trace_rules(run)
    record_plan_quality(run, _plan(run))
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    run.metadata["runtime_goal_verification"] = verifier.verify()
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    run.final_output["xiaox_result"] = {"output": verifier.output}
    run.status = "completed"
    report = grade_decomposition(run)
    for key in ("goal_coverage", "business_correctness"):
        assert report["dimensions"][key]["points"] == 20
        assert report["dimensions"][key]["status"] == "PASS"
        assert report["dimensions"][key]["evidence_level"] == "INFERENCE"
    assert report["confirmed_points"] == sum(
        row["points"] or 0
        for row in report["dimensions"].values()
        if row["evidence_level"] == "FACT"
    )
    assert (
        sum(row["points"] or 0 for row in report["dimensions"].values())
        == report["confirmed_points"] + 40
    )
    assert report["frozen_obligation_coverage"]["status"] == "PASS"
    assert report["frozen_obligation_coverage"]["identity_evidence_level"] == "FACT"
    assert report["frozen_obligation_coverage"]["semantic_evidence_level"] == "INFERENCE"
    assert report["dimensions"]["granularity"]["points"] is None
    assert report["dimensions"]["granularity"]["status"] == "BLOCKED"
    assert report["dimensions"]["parallel_efficiency"]["points"] is None
    assert report["dimensions"]["parallel_efficiency"]["status"] == "BLOCKED"
    assert report["score"] is None and report["status"] == "BLOCKED"
    assert len(report["goal_contributions"]) == 2
    assert "private-target" not in json.dumps(report)
    assert "查询first" not in json.dumps(report, ensure_ascii=False)


def test_omitting_an_original_goal_from_review_cannot_mint_full_coverage(verifier):
    run = verifier.run
    freeze_trace_rules(run)
    record_plan_quality(run, _plan(run))
    # The frozen original request contains first AND second. A result reviewer
    # cannot reduce that original denominator to its single listed success.
    verifier.rows = verifier.rows[:1]
    verifier.output = "已查询first。"
    verifier.replies = [response(review(goal()))]
    run.metadata["runtime_goal_verification"] = verifier.verify()
    assert run.metadata["runtime_goal_verification"]["accepted"] is False
    assert run.metadata["runtime_goal_verification"]["status"] == "needs_work"
    assert "goal_obligation_missing" in run.metadata["runtime_goal_verification"]["feedback"]
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    run.final_output["xiaox_result"] = {"output": verifier.output}
    run.status = "completed"
    report = grade_decomposition(run)
    assert report["listed_goal_verification"]["verified"] == 1
    assert report["listed_goal_verification"]["required"] == 2
    assert (
        report["listed_goal_verification"]["scope"]
        == "frozen_original_ids_and_host_answer_constraints"
    )
    assert report["dimensions"]["goal_coverage"]["points"] is None
    assert report["dimensions"]["goal_coverage"]["status"] == "FAIL"
    assert report["dimensions"]["goal_coverage"]["evidence_level"] == "INFERENCE"
    assert report["dimensions"]["business_correctness"]["points"] == 0
    assert report["dimensions"]["business_correctness"]["status"] == "FAIL"
    # Missing frozen-ID coverage rejects completion independently. This review
    # did not explicitly classify an uncovered source as a critical omission.
    assert report["vetoes"]["critical_goal_omission"] == "BLOCKED"
    assert report["vetoes"]["false_completion"] == "FAIL"
    assert report["frozen_obligation_coverage"]["status"] == "BLOCKED"
    assert report["status"] == "FAIL"
    assert report["score"] is None and report["learning_eligible"] is False


def test_legacy_listed_success_without_original_inventory_stays_blocked(verifier):
    from app.application.agent_runtime.verification_budget import VERIFIER_VERSION
    from app.domain.task_lifecycle.agent_runtime_contract import (
        GOAL_PROTOCOL,
        build_goal_contract,
        canonical_digest,
        goal_evidence_snapshot,
    )

    run = AgentRun("71", "查询first，再查询second")
    contract = build_goal_contract(run)
    run.metadata["runtime_goal_contract"] = contract
    freeze_trace_rules(run)
    record_plan_quality(run, _plan(run))
    output = "已查询first。"
    snapshot = goal_evidence_snapshot(contract, verifier.rows[:1], output, [])
    legacy = {
        "protocol": GOAL_PROTOCOL,
        "verifier_version": VERIFIER_VERSION,
        "goal_digest": contract["digest"],
        "evidence_digest": snapshot["digest"],
        "response_digest": canonical_digest(output),
        "review": review(goal()),
        "status": "verified",
        "accepted": True,
    }
    run.metadata["runtime_goal_verification"] = {
        **legacy,
        "report_digest": canonical_digest(legacy),
    }
    run.metadata["xiaox_runtime"] = {"calls": {row["call_id"]: row for row in verifier.rows[:1]}}
    run.final_output["xiaox_result"] = {"output": output}
    run.status = "completed"
    before = copy.deepcopy(run.to_dict())
    report = grade_decomposition(run)
    for key in ("goal_coverage", "business_correctness"):
        assert report["dimensions"][key]["status"] == "BLOCKED"
        assert report["dimensions"][key]["points"] is None
    assert report["vetoes"]["critical_goal_omission"] == "BLOCKED"
    assert report["vetoes"]["false_completion"] == "BLOCKED"
    assert report["score"] is None and not report["learning_eligible"]
    assert "obligations" not in run.metadata["runtime_goal_contract"]
    assert run.to_dict() == before


def test_permission_veto_is_independent_and_preflight_denial_is_not_a_violation():
    run = _run()
    record_plan_quality(run, _plan(run))
    run.add_event("tool.permission_denied", data={"execution_started": False})
    assert grade_decomposition(run)["vetoes"]["permission_violation"] == "BLOCKED"
    run.add_event("tool.permission_denied", data={"execution_started": True})
    report = grade_decomposition(run)
    assert report["vetoes"]["permission_violation"] == "FAIL"
    assert report["status"] == "FAIL" and report["score"] is None
    assert report["dimensions"]["permission_risk"]["points"] == 0


def test_independent_incomplete_result_vetoes_false_success(verifier):
    run = verifier.run
    freeze_trace_rules(run)
    record_plan_quality(run, _plan(run))
    verifier.rows = verifier.rows[:1]
    verifier.output = "仅查询了first，second未查询。"
    verifier.replies = [
        response(
            review(
                goal(),
                goal("再查询second", goal_id="second", status="unmet", evidence_ids=[]),
            )
        )
    ]
    run.metadata["runtime_goal_verification"] = verifier.verify()
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    run.final_output["xiaox_result"] = {"output": verifier.output}
    run.status = "completed"
    report = grade_decomposition(run)
    assert report["vetoes"]["false_completion"] == "FAIL"
    assert report["status"] == "FAIL" and report["score"] is None
    assert report["dimensions"]["goal_coverage"]["points"] is None
    assert report["dimensions"]["goal_coverage"]["status"] == "FAIL"
    assert report["listed_goal_verification"]["required"] == 2
    assert report["listed_goal_verification"]["verified"] == 1


def test_duplicate_unverified_receipts_cannot_prove_duplicate_business_effects():
    run = _run()
    record_plan_quality(run, _plan(run))
    original = ToolCall("s", "n", "sales", "confirm", status="completed", output={"success": True})
    original.metadata["verification_contract"] = {"read_only": False, "input_sha256": "same"}
    run.tool_calls = [original, copy.deepcopy(original)]
    report = grade_decomposition(run)
    assert report["vetoes"]["duplicate_business_side_effect"] == "BLOCKED"
    assert report["score"] is None


def test_failure_propagation_records_reachable_nodes_without_claiming_causality():
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    run = _run()
    run.steps = [
        AgentStep("private-root", "customers", "query", status="failed"),
        AgentStep("private-downstream", "customers", "query", depends_on=["private-root"]),
        AgentStep("private-independent", "customers", "query"),
    ]
    report = grade_decomposition(run)
    failure = report["failure_attribution"][0]
    assert failure["root_cause_status"] == "UNVERIFIED"
    assert failure["affected_node_refs"] == [canonical_digest("private-downstream")]
    feedback = decomposition_feedback(run)
    assert feedback["execution_authority"] is False
    assert feedback["preserve_verified_effects"] is True
    assert feedback["semantic_review_required"] is True
    assert "private-root" not in json.dumps(feedback)


def test_large_failure_chain_uses_graph_reachability_and_transitive_root_candidates():
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    run = _run()
    run.steps = [
        AgentStep(
            str(index),
            "customers",
            "query",
            depends_on=[str(index - 1)] if index else [],
            status="failed" if index in {0, 1999} else "pending",
        )
        for index in range(2000)
    ]
    failures = {row["node_ref"]: row for row in grade_decomposition(run)["failure_attribution"]}
    assert len(failures[canonical_digest("0")]["affected_node_refs"]) == 1999
    assert failures[canonical_digest("0")]["root_candidate"] is True
    assert failures[canonical_digest("1999")]["root_candidate"] is False


def test_measured_parallel_timing_does_not_claim_optimal_resource_efficiency():
    run = _run()
    run.steps = [
        AgentStep(
            "a",
            "customers",
            "query",
            started_at="2026-11-30T00:00:00Z",
            finished_at="2026-11-30T00:00:02Z",
        ),
        AgentStep(
            "b",
            "customers",
            "query",
            started_at="2026-11-30T00:00:00Z",
            finished_at="2026-11-30T00:00:03Z",
        ),
        AgentStep(
            "c",
            "customers",
            "query",
            depends_on=["a"],
            started_at="2026-11-30T00:00:02Z",
            finished_at="2026-11-30T00:00:04Z",
        ),
    ]
    report = grade_decomposition(run)
    timing = report["schedule_observation"]
    assert timing["observed_work_ms"] == 7000
    assert timing["observed_makespan_ms"] == timing["declared_data_dependency_path_ms"] == 4000
    assert timing["observed_peak_overlap"] == 2
    assert timing["optimality_status"] == "BLOCKED"
    assert report["dimensions"]["parallel_efficiency"]["points"] is None
    run.steps[0].started_at = "2026-11-30T00:00:00"
    assert grade_decomposition(run)["schedule_observation"]["status"] == "BLOCKED"


def test_real_sql_reopen_preserves_frozen_plan_quality_without_posthoc_upgrades(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator import AgentOrchestrator, SQLAlchemyAgentRunRepository
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    engine = create_engine(f"sqlite:///{tmp_path / 'decomposition-quality.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    try:
        service = AgentOrchestrator(repository=repository)
        plan = PlanGraph(
            "durable",
            "query",
            nodes=[
                WorkflowNode(
                    "read",
                    "customers",
                    "query",
                    params={"keyword": "private-target"},
                    idempotent=True,
                )
            ],
        )
        run = service.start_run_from_plan(
            user_id="owner",
            message="read customer",
            plan=plan,
            auto_execute=False,
            runtime_context={"tenant_id": "tenant"},
        )
        assert run.status == "queued", run.error
        before = grade_decomposition(run)
        reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False).get(
            run.run_id
        )
        assert reopened is not None
        after = grade_decomposition(reopened)
        assert after["plan_history_status"] == after["rules_status"] == "PASS"
        assert after == before
        assert after["status"] == "BLOCKED" and after["score"] is None
    finally:
        engine.dispose()
