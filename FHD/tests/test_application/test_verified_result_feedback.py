"""Only committed verified receipts can teach the original task's memory."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.result_verification import (
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_knowledge import RunKnowledge
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.application.agent_orchestrator.trace_payloads import agent_node_output
from tests.test_application.test_result_verification_engine import _passed, _receipt
from tests.test_services.test_conversation_service_push import storage as storage


def verified_run(monkeypatch):
    run, step, call, context = _receipt(output={"success": True, "summary": "Created A"})
    run.metadata["task_context"] = {
        "task_id": "task-original",
        "root_run_id": "root-original",
        "turn_id": "turn-original",
    }
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_: _passed(),
    )
    assert verify_step_result(run=run, step=step, call=call, context=context)["accepted"]
    run.status = "completed"
    run.final_output = {"node_outputs": {step.node_id: copy.deepcopy(step.output)}}
    return run


@pytest.fixture
def remember(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.application.agent_runtime.pipeline.agent_runtime_hooks_enabled", lambda: True
    )
    monkeypatch.setattr(
        "app.application.agent_runtime.pipeline.remember_run_outcome",
        lambda **kw: calls.append(kw) or True,
    )
    return calls


def test_verified_feedback_keeps_original_identity_and_deduplicates(monkeypatch, remember):
    run = verified_run(monkeypatch)
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    planning = RunKnowledge(repository)
    planning.remember_run_outcome_for(run)
    planning.remember_run_outcome_for(run)
    assert len(remember) == 1
    assert remember[0]["success"] is True
    metadata = remember[0]["metadata"]
    assert metadata["run_id"] == run.run_id
    assert metadata["task_id"] == "task-original"
    assert metadata["root_run_id"] == "root-original"
    assert metadata["turn_id"] == "turn-original"
    assert metadata["tenant_id"] == "7"
    assert metadata["verification_status"] == "verified"
    assert len(metadata["evidence_sha256"]) == 64
    assert run.metadata["memory_feedback"]["remembered"] is True


@pytest.mark.parametrize("state", ["running", "queued", "waiting_user", "blocked"])
def test_pending_result_never_becomes_failure_or_success_memory(monkeypatch, remember, state):
    run = verified_run(monkeypatch)
    run.status = state
    RunKnowledge(InMemoryAgentRunRepository()).remember_run_outcome_for(run)
    assert not remember
    assert run.events[-1].data["reason"] == "execution_not_terminal"


def test_uncommitted_terminal_result_never_writes_memory(monkeypatch, remember):
    run = verified_run(monkeypatch)
    RunKnowledge(InMemoryAgentRunRepository()).remember_run_outcome_for(run)
    assert not remember
    assert run.events[-1].data["reason"] == "terminal_receipt_not_committed"


def test_uncommitted_verification_observation_never_writes_memory(monkeypatch, remember):
    run = verified_run(monkeypatch)
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    assert verify_step_result(
        run=run,
        step=run.steps[0],
        call=run.tool_calls[0],
        context=run.metadata["runtime_context"],
    )["accepted"]
    RunKnowledge(repository).remember_run_outcome_for(run)
    assert not remember
    assert run.events[-1].data["reason"] == "terminal_receipt_not_committed"


def test_changed_verification_evidence_cannot_teach_success(monkeypatch, remember):
    run = verified_run(monkeypatch)
    run.tool_calls[0].metadata["verification"]["checks"][0]["evidence"]["row_id"] = 999
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    RunKnowledge(repository).remember_run_outcome_for(run)
    assert not remember
    assert run.events[-1].data["reason"] == "result_not_verified"


def test_failed_run_memory_uses_the_failure_not_an_earlier_success(monkeypatch, remember):
    run = verified_run(monkeypatch)
    run.status, run.error = "failed", "Export failed after customer creation"
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    RunKnowledge(repository).remember_run_outcome_for(run)
    assert remember[0]["success"] is False
    assert remember[0]["summary"] == "Export failed after customer creation"
    assert remember[0]["metadata"]["status"] == "failed"


def test_receipt_projection_preserves_identity_and_negative_verification(monkeypatch):
    run = verified_run(monkeypatch)
    run.metadata["verification"] = {"status": "inconclusive", "accepted": False}
    result = agent_node_output(run, run.steps[0].node_id)
    assert result["success"] is False
    assert result["task_id"] == "task-original"
    assert result["run_id"] == run.run_id
    assert result["turn_id"] == "turn-original"
    result["verification"]["status"] = "forged"
    assert run.metadata["verification"]["status"] == "inconclusive"


def test_missing_node_receipt_cannot_be_invented_from_completed_status(monkeypatch):
    run = verified_run(monkeypatch)
    result = agent_node_output(run, "missing")
    assert result["success"] is False
    assert result["error_code"] == "execution_receipt_missing"


def test_verification_binds_original_credential_and_rechecks_revocation(monkeypatch):
    run, step, call, context = _receipt(read_only=True)
    credential = {"kind": "aiopen", "credential_id": "original", "scopes": ["*"]}
    context["_credential_authorization"] = credential
    run.metadata["runtime_context"] = copy.deepcopy(context)
    spec = ToolActionSpecV2(tool_id=step.tool_id, action=step.action, read_only=True)
    freeze_verification_contract(run, step, call, spec, context)
    monkeypatch.setattr(
        "app.application.aiopen.service.api_key_permits_execution", lambda *_: False
    )
    result = verify_step_result(run=run, step=step, call=call, context=context)
    assert result["code"] == "verification_credential_denied"
    assert result["accepted"] is False
    context["_credential_authorization"] = {**credential, "credential_id": "replacement"}
    result = verify_step_result(run=run, step=step, call=call, context=context)
    assert result["code"] == "verification_binding_invalid"


def test_feedback_retry_keeps_one_original_conversation_receipt(monkeypatch, storage):
    from app.application.agent_runtime.pipeline import remember_run_outcome
    from app.db.models import AIConversation, AIConversationSession

    _, factory, push = storage
    vector_writes = []
    monkeypatch.setattr(
        "app.application.user_memory_vector_app_service.get_user_memory_vector_ingest_app_service",
        lambda: SimpleNamespace(
            ingest_chunks=lambda owner, chunks: (
                vector_writes.append((owner, chunks)) or {"success": True}
            )
        ),
    )
    metadata = {
        "feedback_id": "original-evidence-digest",
        "run_id": "original-run",
        "task_id": "original-task",
        "status": "completed",
        "verification_status": "verified",
    }
    for _ in range(2):
        assert remember_run_outcome(
            user_id="42",
            task="Create A",
            summary="Created A",
            session_id="original-conversation",
            metadata=metadata,
        )
    with factory() as db:
        rows = db.query(AIConversation).order_by(AIConversation.id).all()
        assert [(row.role, row.content) for row in rows] == [
            ("user", "Create A"),
            ("assistant", "Created A"),
        ]
        assert db.query(AIConversationSession).one().message_count == 2
        assert all(
            json.loads(row.conversation_metadata)["task_id"] == "original-task" for row in rows
        )
    push.assert_called_once()
    assert len(vector_writes) == 2
    assert vector_writes[0][0] == vector_writes[1][0] == "42"
    assert vector_writes[0][1][0].chunk_id == vector_writes[1][1][0].chunk_id


@pytest.fixture(params=["memory", "sqlite"])
def dispatch_repository(request, tmp_path):
    if request.param == "memory":
        yield InMemoryAgentRunRepository()
        return
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'dispatch-history.sqlite3'}")
    yield SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    engine.dispose()


def dispatch_run(
    monkeypatch,
    *,
    employee="specialist",
    version="1",
    outcome=True,
    tenant="7",
    mod="",
    selection=None,
    contract=None,
    context_override=None,
):
    from app.application.agent_orchestrator.result_verification import bind_execution_receipt
    from app.application.agent_orchestrator.run_knowledge import bind_employee_dispatch
    from app.application.agent_orchestrator.run_models import LLMCall

    run, step, call, context = _receipt(read_only=outcome == "contract")
    context.update(employee_id=employee, tenant_id=tenant, _mod_authorization={"mod_id": mod})
    context.update(context_override or {})
    run.metadata.update(
        runtime_context=copy.deepcopy(context), task_context={"task_id": run.run_id}
    )
    # Fixture construction has not executed a tool: bind before admitting calls.
    run.status, run.tool_calls = "queued", []
    if contract is not None:
        run.metadata["dispatch_contract"] = copy.deepcopy(contract)
    bind_employee_dispatch(
        run,
        employee_id=employee,
        capability_versions={"finance.reconcile": version},
        selection=selection,
    )
    run.status, run.tool_calls = "running", [call]
    spec = ToolActionSpecV2(
        tool_id=step.tool_id,
        action=step.action,
        read_only=outcome == "contract",
        output_schema={"type": "object", "properties": {"success": {"type": "boolean"}}},
    )
    freeze_verification_contract(run, step, call, spec, context)
    bind_execution_receipt(call)
    evidence = _passed()
    if outcome is False:
        evidence.update(status="failed", code="actual_business_result_mismatch")
        evidence["checks"][0].update(status="failed", evidence={"actual_row_count": 0})
    elif outcome in {"contract", "unknown"}:
        evidence = {"status": "inconclusive", "code": "result_verifier_unavailable", "checks": []}
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_: copy.deepcopy(evidence),
    )
    verify_step_result(run=run, step=step, call=call, context=context)
    call.cost_units, call.duration_ms = 4, 25
    run.llm_calls.append(LLMCall(cost_units=3, latency_ms=15))
    run.status = "failed" if outcome is False else "completed"
    run.final_output = {"node_outputs": {step.node_id: copy.deepcopy(step.output)}}
    return run


def performance(repository, **kwargs):
    from app.application.agent_orchestrator.run_knowledge import employee_performance

    return employee_performance(
        repository,
        user_id="9",
        tenant_id="7",
        candidate_ids={"specialist", "new-employee"},
        capability_ids=["finance.reconcile"],
        **kwargs,
    )


def test_employee_performance_requires_committed_independent_receipts(
    monkeypatch, dispatch_repository
):
    run = dispatch_run(monkeypatch)
    assert performance(dispatch_repository)["specialist"]["sample_size"] == 0
    dispatch_repository.save(run)
    dispatch_repository.save(run)
    run.final_output = {"success": False}  # uncommitted caller changes cannot train the scorer
    summary = performance(dispatch_repository)["specialist"]
    assert summary["verified_successes"] == summary["sample_size"] == 1
    assert summary["evidence_run_ids"] == [run.run_id]
    assert summary["cost_units"] == 7
    assert summary["duration_ms"] == 40
    assert performance(dispatch_repository)["new-employee"]["quality"] == 0.5


def test_mixed_assignment_history_never_attributes_whole_run_to_replacement(
    monkeypatch, dispatch_repository
):
    run = dispatch_run(monkeypatch)
    run.metadata["dispatch_history"] = [{"employee_id": "previous"}]
    dispatch_repository.save(run)
    row = performance(dispatch_repository)["specialist"]
    assert row["sample_size"] == 0 and row["unknown"] == 1


@pytest.mark.parametrize("outcome", ["contract", "unknown"])
def test_employee_self_success_or_contract_only_cannot_improve_score(
    monkeypatch, dispatch_repository, outcome
):
    dispatch_repository.save(dispatch_run(monkeypatch, outcome=outcome))
    summary = performance(dispatch_repository)["specialist"]
    assert summary["sample_size"] == summary["verified_successes"] == 0
    assert summary["quality"] == 0.5
    assert summary["unknown"] == 1


@pytest.mark.parametrize("change", ["receipt", "evidence", "decision", "employee"])
def test_changed_employee_evidence_is_not_a_training_sample(
    monkeypatch, dispatch_repository, change
):
    run = dispatch_run(monkeypatch)
    if change == "receipt":
        run.tool_calls[0].output["id"] = "another-write"
    elif change == "evidence":
        run.tool_calls[0].metadata["verification"]["checks"][0]["evidence"]["row_id"] = 999
    elif change == "decision":
        run.metadata["dispatch_decision"]["selection"] = {"forged": True}
    else:
        run.metadata["runtime_context"]["employee_id"] = "new-employee"
    dispatch_repository.save(run)
    assert all(row["sample_size"] == 0 for row in performance(dispatch_repository).values())


def test_dispatch_binding_is_idempotent_and_persistence_rejects_reassignment(
    monkeypatch, dispatch_repository
):
    from app.application.agent_orchestrator.run_knowledge import bind_employee_dispatch
    from app.domain.task_lifecycle.adapters import LegacyTransitionError

    run = dispatch_run(monkeypatch)
    prior = copy.deepcopy(run.metadata["dispatch_decision"])
    event_count = len(run.events)
    assert (
        bind_employee_dispatch(
            run, employee_id="specialist", capability_versions={"finance.reconcile": "1"}
        )
        == prior
    )
    assert len(run.events) == event_count
    with pytest.raises(ValueError, match="cannot change"):
        bind_employee_dispatch(
            run, employee_id="specialist", capability_versions={"finance.reconcile": "2"}
        )
    dispatch_repository.save(run)
    for field in ("dispatch_decision", "dispatch_contract"):
        changed = dispatch_repository.get(run.run_id)
        changed.metadata[field] = {"replaced": True}
        with pytest.raises(LegacyTransitionError, match="immutable"):
            dispatch_repository.save(changed)
    changed = dispatch_repository.get(run.run_id)
    changed.metadata["runtime_context"]["employee_id"] = "new-employee"
    with pytest.raises(LegacyTransitionError, match="cannot change"):
        dispatch_repository.save(changed)


def test_dispatch_decision_cannot_be_added_after_execution(monkeypatch):
    from app.application.agent_orchestrator.run_knowledge import bind_employee_dispatch

    run = dispatch_run(monkeypatch)
    run.metadata.pop("dispatch_decision")
    with pytest.raises(ValueError, match="after execution"):
        bind_employee_dispatch(
            run, employee_id="specialist", capability_versions={"finance.reconcile": "1"}
        )


def test_employee_performance_is_scoped_and_versioned_before_bounded_read(
    monkeypatch, dispatch_repository
):
    first = dispatch_run(monkeypatch)
    dispatch_repository.save(first)
    dispatch_repository.save(dispatch_run(monkeypatch, tenant="other-tenant"))
    dispatch_repository.save(dispatch_run(monkeypatch, mod="other-mod"))
    assert performance(dispatch_repository, limit=1)["specialist"]["evidence_run_ids"] == [
        first.run_id
    ]
    dispatch_repository.save(dispatch_run(monkeypatch, version="2"))
    summary = performance(
        dispatch_repository, capability_versions={"specialist": {"finance.reconcile": "2"}}
    )["specialist"]
    assert summary["sample_size"] == 1
    assert summary["capability_versions"] == {"finance.reconcile": "2"}
    assert (
        performance(
            dispatch_repository, capability_versions={"specialist": {"finance.reconcile": "3"}}
        )["specialist"]["sample_size"]
        == 0
    )


def test_employee_independent_quality_regression_changes_score_not_authority(
    monkeypatch, dispatch_repository
):
    original_ids = []
    for success in [True] * 5 + [False] * 5:
        run = dispatch_run(monkeypatch, outcome=success)
        dispatch_repository.save(run)
        original_ids.append(run.run_id)
    before = {rid: dispatch_repository.get(rid).to_dict() for rid in original_ids}
    summary = performance(dispatch_repository)["specialist"]
    assert summary["verified_successes"] == summary["verified_failures"] == 5
    assert summary["recent_quality"] == 0
    assert summary["historical_quality"] == 1
    assert summary["degraded"] is True
    assert before == {rid: dispatch_repository.get(rid).to_dict() for rid in original_ids}


def test_dispatch_history_cursor_reads_each_original_once(monkeypatch, dispatch_repository):
    ids = []
    for _ in range(3):
        run = dispatch_run(monkeypatch)
        dispatch_repository.save(run)
        ids.append(run.run_id)
    query = {
        "user_id": "9",
        "tenant_id": "7",
        "mod_id": "",
        "employee_ids": {"specialist"},
        "limit": 2,
    }
    page = dispatch_repository.list_dispatch_history(**query)
    next_page = dispatch_repository.list_dispatch_history(
        **query, before=(page[-1].updated_at, page[-1].run_id)
    )
    assert [run.run_id for run in page + next_page] == ids[::-1]


def test_sql_dispatch_metrics_survive_restart_and_ignore_rolled_back_success(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'durable-dispatch.sqlite3'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    committed = dispatch_run(monkeypatch)
    repository.save(committed)
    original = performance(repository)
    with pytest.raises(RuntimeError, match="rollback"):
        with factory.begin() as db:
            repository.save_in_session(db, dispatch_run(monkeypatch))
            raise RuntimeError("rollback")
    del repository
    reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    assert performance(reopened) == original
    assert performance(reopened)["specialist"]["evidence_run_ids"] == [committed.run_id]
    engine.dispose()


def test_platform_dispatch_scope_is_explicit_even_without_enterprise_tenant(
    monkeypatch, dispatch_repository
):
    from app.application.agent_orchestrator.run_knowledge import employee_performance

    platform_run = dispatch_run(monkeypatch, tenant="")
    dispatch_repository.save(platform_run)
    dispatch_repository.save(dispatch_run(monkeypatch, tenant="7"))
    summary = employee_performance(
        dispatch_repository, user_id="9", tenant_id="", candidate_ids={"specialist"}
    )
    assert summary["specialist"]["evidence_run_ids"] == [platform_run.run_id]
