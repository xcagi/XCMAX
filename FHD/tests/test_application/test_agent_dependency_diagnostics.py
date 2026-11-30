"""Dependency diagnostics reuse the original read-only SQL and replay surfaces."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime

import pytest

from app.application.agent_orchestrator.dependency_runtime import record_dependency_decisions
from app.application.agent_orchestrator.resource_claims import admit_resources
from app.application.agent_orchestrator.result_verification import bind_execution_receipt
from app.application.agent_orchestrator.run_diagnostic_evidence import (
    build_reproduction,
    diagnostic_digest,
    replay_reproduction,
)
from app.application.agent_orchestrator.run_diagnostics import diagnose_run, scan_agent_diagnostics
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from tests.test_application.test_agent_run_diagnostics import ledger as ledger

NOW = 1_800_000_000.0


def _at(value):
    return datetime.fromtimestamp(value, UTC).isoformat()


def _run(*, condition=None, receipt=False):
    source = WorkflowNode("private-source", "private-tool", "read")
    target = WorkflowNode(
        "private-consumer",
        "private-tool",
        "read",
        depends_on=[source.node_id],
        condition=condition
        or {"kind": "verification", "source": source.node_id, "key": "private-receipt-key"},
    )
    plan = PlanGraph("private-plan-name", "private-business-goal", nodes=[source, target])
    steps = [AgentStep(node.node_id, node.tool_id, node.action) for node in plan.nodes]
    steps[0].status = "completed"
    run = AgentRun("private-account", "private-prompt", status="blocked", steps=steps)
    run.metadata.update(
        plan=plan_to_dict(plan),
        dependency_wait=True,
        runtime_context={"tenant_id": "private-tenant"},
    )
    if receipt:
        call = ToolCall(
            steps[0].step_id,
            source.node_id,
            source.tool_id,
            source.action,
            status="completed",
            output={"success": True, "data": "private-output"},
            finished_at=_at(NOW - 1000),
        )
        bind_execution_receipt(call)
        run.tool_calls.append(call)
    record_dependency_decisions(
        run, {target.node_id: {"state": "waiting", "reasons": ["private-error-prose"]}}
    )
    run.events[-1].created_at = run.updated_at = _at(NOW - 1000)
    return run


def test_missing_original_receipt_is_scoped_redacted_and_replayable(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("diagnosis cannot issue a readback or business call")

    monkeypatch.setattr(
        "app.application.agent_orchestrator.result_verification.verify_step_result", forbidden
    )
    run = _run()
    before = run.to_dict()
    finding = diagnose_run(run, now=NOW)
    assert finding["kind"] == "dependency_evidence_missing"
    assert finding["dependency"]["wait_kinds"] == ["verification"]
    assert len(finding["dependency"]["missing_receipt_refs"]) == 1
    assert finding["recovery"][0]["code"] == "reconcile_original_receipt"
    snapshot = build_reproduction(run, now=NOW)
    assert replay_reproduction(snapshot) == finding
    assert run.to_dict() == before
    assert "private-" not in json.dumps(snapshot)
    run.metadata.clear()
    run.tool_calls.clear()
    run.status = "completed"
    assert replay_reproduction(snapshot) == finding


def test_bound_raw_receipt_changes_missing_evidence_to_waiting_leaf():
    run = _run(receipt=True)
    finding = diagnose_run(run, now=NOW)
    assert finding["kind"] == "dependency_wait_stalled"
    assert finding["dependency"]["missing_receipt_refs"] == []
    assert finding["recovery"][0]["code"] == "inspect_waiting_evidence"
    run.tool_calls[0].output["data"] = "changed raw receipt"
    assert diagnose_run(run, now=NOW)["kind"] == "dependency_evidence_missing"


@pytest.mark.parametrize("changed", ["graph", "step"])
def test_old_graph_or_state_projection_is_not_used_as_current_evidence(changed):
    run = _run()
    if changed == "graph":
        run.events[-1].data["plan_sha256"] = "f" * 64
    else:
        run.steps[0].status = "failed"
    finding = diagnose_run(run, now=NOW)
    assert finding["kind"] == "dependency_projection_stale"
    assert finding["dependency"]["waiting_node_refs"] == []
    assert replay_reproduction(build_reproduction(run, now=NOW)) == finding


def test_invalid_reference_and_invalidation_impact_keep_safe_recovery_separate():
    run = _run()
    run.metadata["plan"]["nodes"][1]["depends_on"] = ["private-foreign-node"]
    finding = diagnose_run(run, now=NOW)
    assert finding["kind"] == "dependency_contract_invalid"
    assert "private-" not in json.dumps(build_reproduction(run, now=NOW))
    run = _run()
    run.metadata["dependency_invalidations"] = [
        {
            "status": "invalid",
            "affected_node_ids": [run.steps[0].node_id],
            "reason": "private-revocation-reason",
        }
    ]
    finding = diagnose_run(run, now=NOW)
    assert finding["kind"] == "dependency_invalidated"
    assert len(finding["dependency"]["invalidated_node_refs"]) == 2
    assert finding["recovery"][0]["code"] == "restore_invalidated_evidence"
    assert replay_reproduction(build_reproduction(run, now=NOW)) == finding


@pytest.mark.parametrize("operator", ["all", "any", "at_least"])
def test_future_time_wait_is_not_a_stalled_worker_and_eventually_becomes_due(operator):
    leaves = [{"kind": "event", "key": "after:" + _at(NOW + seconds)} for seconds in (100, 200)]
    condition = {operator: {"count": 2, "of": leaves} if operator == "at_least" else leaves}
    run = _run(condition=condition, receipt=True)
    assert diagnose_run(run, now=NOW) is None
    assert replay_reproduction(build_reproduction(run, now=NOW)) is None
    assert diagnose_run(run, now=NOW + 301)["kind"] == "dependency_wait_stalled"
    run.status = "waiting_approval"
    assert diagnose_run(run, now=NOW + 100000) is None


def test_expired_original_claim_creates_read_only_ssot_diagnostic_without_release(ledger):
    repository, queue, _, _, ssot = ledger
    run = _run(receipt=True)
    run.status, run.steps[1].status = "running", "running"
    run.steps[1].params = {"id": "private-record"}
    repository.save(run)
    call = ToolCall(
        run.steps[1].step_id,
        run.steps[1].node_id,
        "private-tool",
        "read",
        params=copy.deepcopy(run.steps[1].params),
    )
    run.tool_calls.append(call)
    tool = ToolActionSpecV2(
        "private-tool",
        "read",
        risk="high",
        timeout_seconds=1,
        policy={
            "resources": [
                {
                    "kind": "record",
                    "collection": "private-collection",
                    "param": "id",
                    "mode": "write",
                }
            ]
        },
    )
    assert admit_resources(
        repository,
        run,
        call,
        tool,
        runtime_context={"tenant_id": "private-tenant"},
        now=datetime.fromtimestamp(NOW - 1000, UTC),
    )["admitted"]
    before = repository.get(run.run_id).to_dict()
    assert scan_agent_diagnostics(repository=repository, cursor={}, now=NOW) == 1
    assert repository.get(run.run_id).to_dict() == before
    assert queue.get(run.run_id) is None
    evidence = ssot.list_work_orders()[0]["history"][0]["context"]["diagnostic"]
    assert evidence["kind"] == "resource_outcome_unknown"
    assert evidence["diagnosis"] == "suspected" and evidence["business_replay_allowed"] is False
    assert evidence["recovery"][0]["code"] == "reconcile_original_receipt"
    assert replay_reproduction(evidence["reproduction"])["kind"] == "resource_outcome_unknown"
    assert "private-" not in json.dumps(evidence)
    assert scan_agent_diagnostics(repository=repository, cursor={}, now=NOW + 1) == 1
    assert len(ssot.list_work_orders()) == 1


@pytest.mark.parametrize("field", ["dependencies", "resource", "guidance"])
def test_dependency_replay_rejects_private_and_tampered_recovery_fields(field):
    snapshot = build_reproduction(_run(), now=NOW)
    changed = copy.deepcopy(snapshot)
    if field == "dependencies":
        changed["inputs"]["run"]["dependencies"]["private_params"] = "secret"
    elif field == "resource":
        changed["inputs"]["run"]["dependencies"]["resources"].append(
            {
                "call_ref": "call_" + "a" * 32,
                "lease_until": None,
                "outcome_unknown": False,
                "source": "original_call",
                "path": "private-path",
            }
        )
    else:
        changed["expected"]["recovery"][0]["guidance"] = "discard the claim and replay the write"
    changed["sha256"] = diagnostic_digest(
        {key: value for key, value in changed.items() if key != "sha256"}
    )
    with pytest.raises(ValueError):
        replay_reproduction(changed)
