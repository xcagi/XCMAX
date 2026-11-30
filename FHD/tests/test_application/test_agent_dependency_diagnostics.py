"""Dependency diagnostics reuse the original read-only SQL and replay surfaces."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.dependency_runtime import record_dependency_decisions
from app.application.agent_orchestrator.resource_claims import admit_resources
from app.application.agent_orchestrator.result_verification import bind_execution_receipt
from app.application.agent_orchestrator.run_diagnostic_evidence import (
    build_reproduction,
    diagnostic_digest,
    observe_resource_wait_cycle,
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


def _resource_cycle(ledger, monkeypatch):
    from app.application.agent_orchestrator.step_execution import StepExecution

    repository = ledger[0]
    tool = ToolActionSpecV2(
        "private-resource",
        "write",
        risk="high",
        timeout_seconds=3600,
        policy={
            "resources": [
                {"kind": "record", "collection": "private-records", "param": "id", "mode": "write"}
            ]
        },
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_spec.get_tool_action_spec", lambda *_: tool
    )
    runs = []
    for index in (1, 2):
        held = AgentStep("held", tool.tool_id, tool.action, params={"id": index}, status="running")
        waiting = AgentStep("waiting", tool.tool_id, tool.action, params={"id": 3 - index})
        run = AgentRun("private-owner", "private-goal", status="running", steps=[held, waiting])
        run.metadata.update(
            runtime_context={"tenant_id": "private-tenant"},
            task_context={"task_id": run.run_id},
        )
        repository.save(run)
        call = ToolCall(held.step_id, held.node_id, held.tool_id, held.action, params=held.params)
        run.tool_calls.append(call)
        assert admit_resources(
            repository,
            run,
            call,
            tool,
            runtime_context=run.metadata["runtime_context"],
            now=datetime.fromtimestamp(NOW, UTC),
        )["admitted"]
        runs.append(run)

    def forbidden(*_args, **_kwargs):
        pytest.fail("resource wait must precede tool execution")

    usage = SimpleNamespace(refresh_run_cost_metadata=lambda run: None)
    executor = StepExecution(
        repository,
        SimpleNamespace(execute=forbidden, execute_with_deadline=forbidden),
        usage,
        SimpleNamespace(action_spec=lambda *_: tool),
        attach_artifacts=forbidden,
        observe=forbidden,
    )
    for run in runs:
        executor.execute_step(
            run, run.steps[1], runtime_context=run.metadata["runtime_context"], node_outputs={}
        )
        assert run.status == "blocked" and run.steps[1].status == "pending"
        assert run.tool_calls[-1].output["execution_state"] == "not_executed"
    return [repository.get(run.run_id) for run in runs]


def test_current_sql_wait_cycle_is_bounded_replayable_and_never_mutates_calls(ledger, monkeypatch):
    repository, queue, _, _, ssot = ledger
    first, second = _resource_cycle(ledger, monkeypatch)
    before = {run.run_id: repository.get(run.run_id).to_dict() for run in (first, second)}
    observation = observe_resource_wait_cycle(
        repository, first, now=datetime.fromtimestamp(NOW, UTC)
    )
    cycle = observation["cycle_refs"]
    assert cycle[0] == cycle[-1] and set(cycle) == {first.run_id, second.run_id}
    assert not observation["truncated"] and not observation["unavailable"]
    bounded = observe_resource_wait_cycle(
        repository, first, now=datetime.fromtimestamp(NOW, UTC), limit=1
    )
    assert bounded["truncated"] and not bounded["cycle_refs"]
    finding = diagnose_run(first, now=NOW, resource_observation=observation)
    assert finding["kind"] == "resource_wait_cycle"
    assert finding["recovery"][0]["code"] == "inspect_resource_wait_cycle"
    reproduction = build_reproduction(first, now=NOW, resource_observation=observation)
    assert replay_reproduction(reproduction) == finding
    assert "private-" not in json.dumps(reproduction)
    assert scan_agent_diagnostics(repository=repository, cursor={}, now=NOW) == 2
    assert all(
        order["history"][0]["context"]["diagnostic"]["kind"] == "resource_wait_cycle"
        for order in ssot.list_work_orders()
    )
    assert {run_id: repository.get(run_id).to_dict() for run_id in before} == before
    assert all(queue.get(run_id) is None for run_id in before)


@pytest.mark.parametrize("fault", ["foreign", "stale_attempt", "step_finished", "missing_scope"])
def test_resource_cycle_does_not_follow_anonymous_or_stale_waits(ledger, monkeypatch, fault):
    from app.db.models.agent import AgentRunRecord

    repository, _, factory, _, _ = ledger
    first, second = _resource_cycle(ledger, monkeypatch)
    changed = first if fault == "missing_scope" else second
    if fault == "foreign":
        changed.metadata["runtime_context"]["tenant_id"] = "private-other-tenant"
    elif fault == "missing_scope":
        changed.metadata["runtime_context"].pop("tenant_id")
    elif fault == "stale_attempt":
        step = changed.steps[1]
        changed.tool_calls.append(
            ToolCall(step.step_id, step.node_id, step.tool_id, step.action, status="failed")
        )
    else:
        changed.steps[1].status = "completed"
    # Direct SQL corruption exercises the reader independently of ordinary-save guards.
    with factory.begin() as db:
        db.get(AgentRunRecord, changed.run_id).payload_json = json.dumps(changed.to_dict())
    first = repository.get(first.run_id)
    first.metadata["resource_wait"]["blockers"] = [
        {"code": "resource_busy", "run_id": second.run_id, "call_id": second.tool_calls[0].call_id}
    ]
    observed = observe_resource_wait_cycle(repository, first, now=datetime.fromtimestamp(NOW, UTC))
    assert observed["cycle_refs"] == []
    if fault in {"foreign", "missing_scope"}:
        assert observed["unavailable"]
        assert second.run_id not in observed["observed_run_refs"]
    assert len(repository.get(first.run_id).tool_calls) == 2


def test_older_dependency_reproduction_without_resource_cycle_fields_remains_readable():
    snapshot = build_reproduction(_run(receipt=True), now=NOW)
    snapshot["inputs"]["run"]["dependencies"].pop("resource_wait")
    snapshot["expected"]["dependency"].pop("resource_wait")
    snapshot["sha256"] = diagnostic_digest(
        {key: value for key, value in snapshot.items() if key != "sha256"}
    )
    assert replay_reproduction(snapshot)["kind"] == "dependency_wait_stalled"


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
