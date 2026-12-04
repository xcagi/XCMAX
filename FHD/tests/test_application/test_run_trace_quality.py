"""Quality is recomputed from bound evidence; a score never grants acceptance."""

from __future__ import annotations

import copy
import json

import pytest

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, LLMCall, ToolCall
from app.application.agent_orchestrator.trace_observation import (
    compare_trace_cohorts,
    freeze_trace_rules,
    grade_trace,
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
