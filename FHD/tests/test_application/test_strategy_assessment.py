"""Candidate observations cannot execute tools or turn estimates into evidence."""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.plan_revision import PlanRevision, PlanRevisionError
from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.strategy_assessment import (
    assess_candidate,
    candidate_quality,
)
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode


def _fixture():
    run = AgentRun("owner", "Keep the original goal", status="failed")
    run.metadata["runtime_context"] = {"tenant_id": "one"}
    contract = {"goal_refs": ["old"], "acceptance": ["same result"], "output_schema": {}}
    run.metadata["plan"] = {
        "nodes": [{"node_id": "old"}],
        "metadata": {"node_contracts": {"old": contract}},
    }
    revision = PlanRevision(
        goal_digest="a" * 64,
        base_version=0,
        reason="Use a different available method",
        replacements={"old": ["read", "write"]},
        output_sources={"old": "write"},
        nodes=[
            {"node_id": "read", "tool_id": "assessment_fixture", "action": "read"},
            {
                "node_id": "write",
                "tool_id": "assessment_fixture",
                "action": "write",
                "depends_on": ["read"],
            },
        ],
        contracts={"read": contract, "write": contract},
        estimated_cost_units=9,
        estimated_duration_ms=50,
    )
    specs = {
        "read": ToolActionSpecV2(
            "assessment_fixture",
            "read",
            read_only=True,
            risk="low",
            cost_units=2,
            timeout_seconds=4,
            permission="inspect",
            output_schema={"type": "object"},
        ),
        "write": ToolActionSpecV2(
            "assessment_fixture",
            "write",
            risk="medium",
            cost_units=3,
            timeout_seconds=8,
            permission="change",
            output_schema={"type": "object"},
        ),
    }
    graph = PlanGraph("original", run.message, nodes=[node.to_node() for node in revision.nodes])
    return run, revision, graph, specs


def _verified_call(monkeypatch, run, node, spec, duration=10):
    step = AgentStep(
        node.node_id,
        node.tool_id,
        node.action,
        params=copy.deepcopy(node.params),
        status="completed",
        output={"success": True},
        depends_on=list(node.depends_on),
    )
    call = ToolCall(
        step.step_id,
        step.node_id,
        step.tool_id,
        step.action,
        params=copy.deepcopy(step.params),
        output=copy.deepcopy(step.output),
        status="completed",
        duration_ms=duration,
        finished_at="2026-11-30T00:00:01+00:00",
    )
    run.steps.append(step)
    run.tool_calls.append(call)
    freeze_verification_contract(run, step, call, spec, run.metadata["runtime_context"])
    bind_execution_receipt(call)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_: {
            "status": "verified",
            "code": "fixture_independent_readback",
            "checks": [
                {
                    "check_id": "readback",
                    "status": "passed",
                    "source": "fixture",
                    "evidence": {"original": call.call_id},
                }
            ],
        },
    )
    assert (
        verify_step_result(run=run, step=step, call=call, context=run.metadata["runtime_context"])[
            "status"
        ]
        == "verified"
    )
    return call


def test_contract_features_are_labelled_and_do_not_execute_or_mutate(monkeypatch):
    run, revision, graph, specs = _fixture()
    original = copy.deepcopy(run.to_dict())

    def unexpected(*args, **kwargs):
        pytest.fail("Assessment must not execute a tool or independently re-read a business system")

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        unexpected,
    )
    result = assess_candidate(run, revision, graph, specs, [], 0.9)
    assert result["cost"]["admission_estimate_units"] == 9
    assert result["cost"]["catalog_lower_bound_units"] == 5
    assert result["duration"]["expected_duration_ms"] is None
    assert result["duration"]["timeout_upper_bounds_ms"] == {"read": 4000, "write": 8000}
    assert result["duration"]["observed_critical_path_ms"] is None
    assert result["success_probability"]["source"] == "model_estimate"
    assert result["success_probability"]["measured_success_rate"] is None
    assert result["success_probability"]["calibrated"] is False
    assert result["resource_feasibility"]["status"] == "unknown"
    assert result["coverage"]["frozen_contracts_preserved"] is True
    assert result["preview"]["execution_status"] == "not_run"
    assert [node["may_write"] for node in result["risk"]["nodes"]] == [False, True]
    assert [node["approval_review_required"] for node in result["risk"]["nodes"]] == [False, True]
    assert run.to_dict() == original
    assert assess_candidate(run, revision, graph, specs, [], 0.9) == result


@pytest.mark.parametrize("probability", [float("nan"), float("inf"), -0.1, 1.1, True, "0.9"])
def test_nonfinite_or_untyped_probability_cannot_masquerade_as_confidence(probability):
    with pytest.raises(PlanRevisionError, match="probability"):
        assess_candidate(*_fixture(), [], probability)


@pytest.mark.parametrize("cost", [-1, True, float("inf"), float("nan")])
def test_catalog_cost_must_be_a_nonnegative_integer(cost):
    run, revision, graph, specs = _fixture()
    specs["read"] = replace(specs["read"], cost_units=cost)
    with pytest.raises(PlanRevisionError, match="catalog cost"):
        assess_candidate(run, revision, graph, specs, [])


def test_catalog_lower_bound_and_inherited_approval_survive_model_estimates():
    run, revision, graph, specs = _fixture()
    revision.estimated_cost_units = 0
    graph.metadata["approval_required_node_ids"] = ["read"]
    result = assess_candidate(run, revision, graph, specs, [])
    assert result["cost"]["admission_estimate_units"] == 5
    assert result["risk"]["nodes"][0]["approval_review_required"] is True
    assert result["success_probability"]["source"] == "unknown"


def test_foreign_or_duplicate_evidence_ids_are_rejected():
    for identities in (["another-run-call"], ["same", "same"]):
        with pytest.raises(PlanRevisionError, match="Evidence"):
            assess_candidate(*_fixture(), identities)


@pytest.mark.parametrize("tamper", ["output", "report", "scope", "unknown", "pending", "duplicate"])
def test_tampered_or_unsettled_original_receipts_are_not_candidate_evidence(monkeypatch, tamper):
    run, revision, graph, specs = _fixture()
    call = _verified_call(monkeypatch, run, graph.nodes[0], specs["read"])
    if tamper == "output":
        call.output["extra"] = "changed"
    elif tamper == "report":
        call.metadata["verification"]["checks"][0]["evidence"] = {"changed": True}
    elif tamper == "scope":
        run.metadata["runtime_context"]["tenant_id"] = "other"
    elif tamper == "unknown":
        call.output["execution"] = {"outcome": "unknown"}
    elif tamper == "pending":
        call.status = "running"
    else:
        run.tool_calls.append(copy.deepcopy(call))
    with pytest.raises(PlanRevisionError):
        assess_candidate(run, revision, graph, specs, [call.call_id])


def test_independent_observation_measures_only_same_executed_graph(monkeypatch):
    run, revision, graph, specs = _fixture()
    calls = [
        _verified_call(monkeypatch, run, node, specs[node.node_id], duration)
        for node, duration in zip(graph.nodes, [10, 25], strict=True)
    ]
    result = assess_candidate(run, revision, graph, specs, [call.call_id for call in calls])
    assert result["duration"]["observed_critical_path_ms"] == 35
    assert result["duration"]["predicts_future_duration"] is False
    assert all(not row["proves_candidate_execution"] for row in result["evidence"])
    graph.nodes[1].params = {"changed": True}
    assert (
        assess_candidate(run, revision, graph, specs, [call.call_id for call in calls])["duration"][
            "observed_critical_path_ms"
        ]
        is None
    )


def test_contract_only_read_is_not_an_independent_preview(monkeypatch):
    run, revision, graph, specs = _fixture()
    call = _verified_call(monkeypatch, run, graph.nodes[0], specs["read"])
    report = call.metadata["verification"]
    report["status"] = "not_required"
    report["report_sha256"] = canonical_hash(
        {key: value for key, value in report.items() if key != "report_sha256"}
    )
    with pytest.raises(PlanRevisionError, match="independent"):
        assess_candidate(run, revision, graph, specs, [call.call_id])


def _ledger(run, revision):
    candidate = {"candidate_id": "chosen", "revision": revision.model_dump(mode="json")}
    batch = {
        "batch_id": "batch",
        "context_digest": "c" * 64,
        "base_version": 0,
        "candidates": [candidate],
        "results": [{"candidate_id": "chosen", "status": "viable"}],
    }
    run.metadata["strategy_candidates"] = {"protocol": "strategy_candidates.v1", "batches": [batch]}
    run.metadata["plan_revision"] = {
        "version": 1,
        "history": [
            {
                "version": 1,
                "base_version": 0,
                "proposal": copy.deepcopy(candidate["revision"]),
                "selected_strategy": {
                    "batch_id": "batch",
                    "candidate_id": "chosen",
                    "candidate_digest": canonical_hash(candidate),
                    "context_digest": batch["context_digest"],
                },
            }
        ],
    }
    return batch


def test_quality_replay_and_real_outcome_link_without_learning_claims(monkeypatch):
    run, revision, graph, specs = _fixture()
    _ledger(run, revision)
    for node in graph.nodes:
        _verified_call(monkeypatch, run, node, specs[node.node_id])
    run.status = "completed"
    before = copy.deepcopy(run.to_dict())
    result = candidate_quality(run)
    assert result["observed_outcome"] == "verified_local_effect"
    assert result["counts"]["committed"] == 1
    assert len(result["verified_replacement_call_ids"]) == 2
    assert result["policy_improvement"] == "not_evaluated"
    assert result["automatically_applied"] is False
    assert candidate_quality(run) == result and run.to_dict() == before


@pytest.mark.parametrize("defect", ["no_calls", "wrong_candidate", "wrong_proposal", "unknown"])
def test_quality_does_not_infer_success_from_completed_or_selection_flags(monkeypatch, defect):
    run, revision, graph, specs = _fixture()
    _ledger(run, revision)
    if defect != "no_calls":
        call = _verified_call(monkeypatch, run, graph.nodes[0], specs["read"])
    if defect == "wrong_candidate":
        run.metadata["plan_revision"]["history"][0]["selected_strategy"]["candidate_digest"] = (
            "f" * 64
        )
    elif defect == "wrong_proposal":
        run.metadata["plan_revision"]["history"][0]["proposal"]["reason"] = "another method"
    elif defect == "unknown":
        call.output["execution"] = {"outcome": "unknown"}
    run.status = "completed"
    assert candidate_quality(run)["observed_outcome"] in {"unverified", "unknown"}


def test_quality_counts_preserve_rejections_and_stale_versions():
    run, revision, _, _ = _fixture()
    batch = _ledger(run, revision)
    run.metadata["plan_revision"]["history"] = []
    batch["candidates"].append({"candidate_id": "denied", "revision": {}})
    batch["results"].append({"candidate_id": "denied", "status": "rejected"})
    result = candidate_quality(run)
    assert result["counts"] == {
        "total": 2,
        "viable": 0,
        "rejected": 1,
        "stale": 1,
        "pending": 0,
        "committed": 0,
    }
    assert result["observed_outcome"] == "failed"


def test_omitted_goal_is_reported_as_lost_contract_coverage():
    run, revision, graph, specs = _fixture()
    for contract in revision.contracts.values():
        contract.goal_refs = ["different"]
    result = assess_candidate(run, revision, graph, specs, [])
    assert result["coverage"]["frozen_contracts_preserved"] is False


def test_specs_must_cover_exact_current_candidate_actions():
    run, revision, graph, specs = _fixture()
    specs["read"] = replace(specs["read"], action="different")
    with pytest.raises(PlanRevisionError, match="spec differ"):
        assess_candidate(run, revision, graph, specs, [])


def _host_probe(run, revision):
    run.metadata["runtime_context"]["parent_run_id"] = "parent"
    node = revision.nodes[0]
    row = {
        "protocol": "strategy_evidence.v1",
        "parent_run_id": "parent",
        "owner_id": run.user_id,
        "tenant_id": "one",
        "mod_id": "",
        "source": "original_parent_read_only",
        "verification_level": "contract_checked_observation",
        "tool_id": node.tool_id,
        "action": node.action,
        "input_sha256": canonical_hash(node.params),
        "business_effect_verified": False,
        "proves_candidate_execution": False,
    }
    row["source_digest"] = canonical_hash(row)
    return row


def test_host_probe_is_scoped_observation_not_candidate_success():
    run, revision, graph, specs = _fixture()
    row = _host_probe(run, revision)
    result = assess_candidate(run, revision, graph, specs, [], host_probe_evidence=[row])
    assert result["evidence"][0]["matching_node_ids"] == ["read"]
    assert result["success_probability"]["sample_count"] == 0
    assert result["preview"]["execution_status"] == "not_run"
    assert result["duration"]["observed_critical_path_ms"] is None
    assert "matching_node_ids" not in row


@pytest.mark.parametrize("change", ["scope", "claim", "digest", "duplicate"])
def test_host_evidence_projection_cannot_change_scope_or_strength(change):
    run, revision, graph, specs = _fixture()
    row = _host_probe(run, revision)
    if change == "scope":
        row["parent_run_id"] = "other"
    elif change == "claim":
        row["proves_candidate_execution"] = True
    elif change == "digest":
        row["input_sha256"] = "changed"
    with pytest.raises(PlanRevisionError, match="scope or digest"):
        assess_candidate(
            run,
            revision,
            graph,
            specs,
            [],
            host_probe_evidence=[row, row] if change == "duplicate" else [row],
        )
