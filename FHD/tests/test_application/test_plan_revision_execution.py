"""Execution-boundary races and compensation evidence on the original run ledger."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.compensation import execute_authorized_compensation
from app.application.agent_orchestrator.plan_revision import (
    PlanRevision,
    frozen_verified_results,
    goal_digest,
)
from app.application.agent_orchestrator.plan_revision_execution import check_step_revision
from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
from app.application.agent_orchestrator.redecomposition import reserve_redecomposition_attempt
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    AgentStep,
    ToolCall,
    active_plan_steps,
)
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_usage import RunUsageLedger
from app.application.agent_orchestrator.runtime_dependencies import RuntimeDependencies
from app.application.agent_orchestrator.step_execution import StepExecution
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, ToolValidationResult
from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict

OUTPUT = {"type": "object", "required": ["success"], "properties": {"success": {"type": "boolean"}}}


def _original():
    nodes = [
        WorkflowNode("failed", "revision_fixture", "read", idempotent=True),
        WorkflowNode(
            "independent", "revision_fixture", "read", params={"key": "kept"}, idempotent=True
        ),
    ]
    plan = PlanGraph("original-plan", "original goal", nodes=nodes)
    return AgentRun(
        user_id="owner",
        message="original goal",
        run_id="revision_execution_fixture",
        status="failed",
        plan_id=plan.plan_id,
        metadata={"plan": plan_to_dict(plan)},
        steps=[
            AgentStep(
                node.node_id,
                node.tool_id,
                node.action,
                params=copy.deepcopy(node.params),
                idempotent=True,
                status="failed" if node.node_id == "failed" else "pending",
            )
            for node in nodes
        ],
    )


def _revision(run):
    return PlanRevision.model_validate(
        {
            "base_version": 0,
            "goal_digest": goal_digest(run),
            "reason": "Change failed method",
            "replacements": {"failed": ["replacement"]},
            "output_sources": {"failed": "replacement"},
            "nodes": [
                {
                    "node_id": "replacement",
                    "tool_id": "revision_fixture",
                    "action": "alternate",
                    "risk": "low",
                    "idempotent": True,
                }
            ],
            "contracts": {
                "replacement": {
                    "goal_refs": ["failed"],
                    "acceptance": ["original goal"],
                    "output_schema": OUTPUT,
                }
            },
        }
    )


def _commit_replacement(repository, run_id):
    previous = repository.get(run_id)
    assert previous is not None
    revision = _revision(previous)
    reserved = copy.deepcopy(previous)
    reserve_redecomposition_attempt(
        reserved,
        attempt_id="race-proposal",
        expected_version=0,
        proposal=revision.model_dump(mode="json"),
    )
    assert repository.save_if_unchanged(reserved, previous)
    previous = repository.get(run_id)
    assert previous is not None
    candidate = prepare_plan_revision(previous, revision)
    assert repository.commit_plan_revision(candidate, previous)


def _executor(repository, calls, *, read_only=True):
    spec = ToolActionSpecV2(
        "revision_fixture",
        "read",
        risk="low",
        idempotent=read_only,
        read_only=read_only,
        cost_units=0,
        output_schema=OUTPUT,
    )

    def validate(tool_id, action, params):
        return ToolValidationResult(True, tool_id, action, spec)

    class ExternalBoundary:
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            calls.append((step.step_id, copy.deepcopy(step.params)))
            return {"success": True}

    dependencies = RuntimeDependencies(lambda *_: spec, validate, lambda run: None)
    executor = StepExecution(
        repository,
        ExternalBoundary(),
        RunUsageLedger(dependencies),
        dependencies,
        attach_artifacts=lambda *args, **kwargs: None,
        observe=lambda *args, **kwargs: {},
    )
    return executor, spec


def test_revision_committing_between_initial_fence_and_durable_admission_never_dispatches():
    class CommitBeforeAdmission(InMemoryAgentRunRepository):
        armed = False
        committed = False

        def save(self, run):
            if self.armed and any(call.status == "running" for call in run.tool_calls):
                self.armed = False
                _commit_replacement(self, run.run_id)
                self.committed = True
            return super().save(run)

    repository = CommitBeforeAdmission()
    initial = _original()
    repository.save(initial)
    stale = repository.get(initial.run_id)
    assert stale is not None
    step = stale.steps[1]
    calls = []
    executor, _spec = _executor(repository, calls)
    repository.armed = True
    with pytest.raises(WorkerLeaseLost):
        executor.execute_step(stale, step, runtime_context={}, node_outputs={})
    assert repository.committed is True
    assert calls == []
    current = repository.get(initial.run_id)
    assert current.metadata["plan_revision"]["version"] == 1
    assert current.tool_calls == []
    assert {item.node_id for item in active_plan_steps(current)} == {"independent", "replacement"}


def test_compensation_name_without_persisted_membership_has_no_fence_authority():
    repository = InMemoryAgentRunRepository()
    run = _original()
    repository.save(run)
    forged = AgentStep("compensation_model_chosen", "revision_fixture", "read")
    with pytest.raises(WorkerLeaseLost):
        check_step_revision(repository, run, forged)


def test_registered_compensation_still_requires_current_version_and_exact_operation():
    repository = InMemoryAgentRunRepository()
    run = _original()
    compensation = AgentStep(
        "compensation_host_owned", "revision_fixture", "read", params={"key": "kept"}
    )
    run.steps.append(compensation)
    run.metadata["compensation_step_ids"] = [compensation.step_id]
    repository.save(run)
    check_step_revision(repository, run, compensation)
    forged = copy.deepcopy(compensation)
    forged.params["key"] = "different"
    with pytest.raises(WorkerLeaseLost):
        check_step_revision(repository, run, forged)
    run.metadata["plan_revision"] = {"version": 1}
    with pytest.raises(WorkerLeaseLost):
        check_step_revision(repository, run, compensation)


def _delegated_current(*, deadline=1015.0):
    repository = InMemoryAgentRunRepository()
    parent = AgentRun(
        user_id="owner",
        message="original goal",
        run_id="original_owner",
        status="running",
        metadata={"xiaox_runtime": {"execution_deadline_at": deadline, "deadline_at": 1200.0}},
    )
    repository.save(parent)
    child = _original()
    child.status = "queued"
    child.metadata.update(
        plan_revision={"version": 1}, runtime_context={"parent_run_id": parent.run_id}
    )
    repository.save(child)
    return repository, parent, child


def test_revised_dispatch_preserves_original_execution_deadline_without_reset(monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.plan_revision_execution.time.time", lambda: 1000.0
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.plan_revision_execution.time.monotonic", lambda: 2000.0
    )
    repository, _parent, child = _delegated_current()
    assert check_step_revision(repository, child, child.steps[1]) == 2015.0


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_pending_parent_stop_prevents_revised_tool_admission(action, monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.plan_revision_execution.time.time", lambda: 1000.0
    )
    repository, parent, child = _delegated_current()
    command = repository.request_task_control(parent.run_id, action, requested_by="owner")
    assert command.status == "requested"
    with pytest.raises(WorkerLeaseLost, match="parent control"):
        check_step_revision(repository, child, child.steps[1])


def test_elapsed_original_parent_budget_blocks_new_revision_action(monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.plan_revision_execution.time.time", lambda: 1000.0
    )
    repository, _parent, child = _delegated_current(deadline=999.0)
    with pytest.raises(WorkerLeaseLost, match="lifetime budget"):
        check_step_revision(repository, child, child.steps[1])


def test_compensation_is_durable_before_dispatch_but_not_forward_goal_progress(monkeypatch):
    repository = InMemoryAgentRunRepository()
    run = _original()
    repository.save(run)
    run = repository.get(run.run_id)
    assert run is not None
    calls = []
    executor, spec = _executor(repository, calls, read_only=False)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_spec.validate_tool_call",
        lambda tool, action, params: ToolValidationResult(True, tool, action, spec),
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial", lambda *args: None
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repair.RunRepair.can_auto_execute",
        lambda *args: True,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **kwargs: {
            "status": "verified",
            "code": "fixture_inverse_observed",
            "checks": [
                {
                    "check_id": "inverse",
                    "status": "passed",
                    "source": "independent_fixture",
                    "evidence": {"absent": True},
                }
            ],
        },
    )
    admissions = []

    def execute(run, step, *, runtime_context, node_outputs):
        stored = repository.get(run.run_id)
        assert stored is not None
        assert step.step_id in stored.metadata["compensation_step_ids"]
        assert any(item.step_id == step.step_id for item in stored.steps)
        admissions.append(step.step_id)
        executor.execute_step(run, step, runtime_context=runtime_context, node_outputs=node_outputs)

    service = SimpleNamespace(
        _repo=repository, _step_cost_units=lambda step: 0, _execute_step=execute
    )
    for _ in range(2):
        result = execute_authorized_compensation(
            service, run, "revision_fixture", "read", {"undo": "original"}, runtime_context={}
        )
        assert result["success"] is True and result["independently_verified"] is True
    assert len(admissions) == len(calls) == 1
    stored = repository.get(run.run_id)
    assert len(stored.tool_calls) == 1
    assert stored.tool_calls[0].status == "completed"
    assert (stored.tool_calls[0].metadata["verification"] or {})["status"] == "verified"
    assert {step.node_id for step in active_plan_steps(stored)} == {"failed", "independent"}
    assert frozen_verified_results(stored) == []


def test_revised_failure_keeps_independently_verified_sibling_write_settled(monkeypatch):
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.infrastructure.xiaox.receipts import read_call_receipt

    parent = AgentRun(user_id="owner", message="original goal", run_id="parent")
    completed = AgentStep(
        "kept_write",
        "revision_fixture",
        "write",
        params={"key": "saved"},
        status="completed",
        output={"success": True},
        attempt_count=1,
    )
    failed = AgentStep(
        "failed_read",
        "revision_fixture",
        "read",
        idempotent=True,
        status="failed",
        output={"success": False, "error_code": "business_rule"},
        attempt_count=1,
    )
    original = {"tool_id": "revision_fixture", "action": "original", "params": {}}
    graph = PlanGraph(
        "p",
        "original goal",
        nodes=[
            WorkflowNode(
                step.node_id,
                step.tool_id,
                step.action,
                params=copy.deepcopy(step.params),
                idempotent=step.idempotent,
            )
            for step in (completed, failed)
        ],
    )
    context = {"parent_run_id": parent.run_id}
    child = AgentRun(
        user_id="owner",
        message="original goal",
        run_id="child",
        status="failed",
        plan_id="p",
        steps=[completed, failed],
        metadata={
            "runtime_context": context,
            "task_context": {"task_id": "child-task"},
            "plan": plan_to_dict(graph),
            "plan_revision": {"version": 1, "history": [{"plan": {"nodes": [original]}}]},
        },
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **kwargs: {
            "status": "verified",
            "code": "fixture_saved_fact_observed",
            "checks": [
                {
                    "check_id": "saved",
                    "status": "passed",
                    "source": "independent_fixture",
                    "evidence": {"key": "saved"},
                }
            ],
        },
    )
    for step in child.steps:
        record = ToolCall(
            step.step_id,
            step.node_id,
            step.tool_id,
            step.action,
            params=copy.deepcopy(step.params),
            output=copy.deepcopy(step.output),
            status=step.status,
            metadata={"attempt_count": 1},
        )
        child.tool_calls.append(record)
        spec = ToolActionSpecV2(
            step.tool_id, step.action, read_only=step is failed, output_schema=OUTPUT
        )
        freeze_verification_contract(child, step, record, spec, context)
        bind_execution_receipt(record)
        verify_step_result(run=child, step=step, call=record, context=context)
    original_receipt = copy.deepcopy(child.tool_calls[0].to_dict())
    binding = SimpleNamespace(run=parent, run_id=parent.run_id, metadata={})
    store = SimpleNamespace(
        repository=SimpleNamespace(get=lambda run_id: child),
        _validate_goal=lambda run, metadata: None,
    )
    receipt = read_call_receipt(
        store,
        binding,
        {
            **original,
            "fingerprint": canonical_digest(original),
            "call_id": "original",
            "child_run_id": child.run_id,
            "child_task_id": "child-task",
        },
    )
    assert receipt["status"] == "failed"
    assert receipt["reconciliation_required"] is False
    assert receipt["success"] is receipt["verified"] is False
    assert receipt["recovery"]["failures"][0]["node_id"] == failed.node_id
    assert frozen_verified_results(child)[0]["node_id"] == completed.node_id
    assert child.tool_calls[0].to_dict() == original_receipt
