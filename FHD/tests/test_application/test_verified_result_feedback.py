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


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_verified_feedback_keeps_original_identity_and_deduplicates(monkeypatch, remember, status):
    run = verified_run(monkeypatch)
    run.status = status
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


@pytest.mark.parametrize(
    "state",
    ["running", "queued", "waiting_user", "waiting_input", "waiting_auth", "blocked", "unknown"],
)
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


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_changed_verification_evidence_cannot_teach_success(monkeypatch, remember, status):
    run = verified_run(monkeypatch)
    run.status = status
    run.tool_calls[0].metadata["verification"]["checks"][0]["evidence"]["row_id"] = 999
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    RunKnowledge(repository).remember_run_outcome_for(run)
    assert not remember
    assert run.events[-1].data["reason"] == "result_not_verified"


@pytest.mark.parametrize(
    "scope", ["external_tool_receipt", "task_admission", "super_employee_outbox"]
)
def test_accepted_limited_receipt_cannot_teach_business_success(monkeypatch, remember, scope):
    run = verified_run(monkeypatch)
    # This unit fixture supplies a limited report through the original verifier;
    # it is not evidence that a real external business action was completed.
    limited = _passed()
    if scope == "super_employee_outbox":
        limited["checks"][0]["source"] = scope
    else:
        limited["checks"][0]["evidence"]["completion_scope"] = scope
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_: copy.deepcopy(limited),
    )
    assert (
        verify_step_result(
            run=run,
            step=run.steps[0],
            call=run.tool_calls[0],
            context=run.metadata["runtime_context"],
        )["accepted"]
        is True
    )
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    RunKnowledge(repository).remember_run_outcome_for(run)
    assert run.status == repository.get(run.run_id).status == "completed"
    assert not remember
    assert run.events[-1].data["reason"] == "result_not_verified"


def test_timed_out_never_becomes_failure_memory(monkeypatch, remember):
    run = verified_run(monkeypatch)
    run.status, run.error = "timed_out", "worker connection lost"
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


def _classified_runtime(*, business=False):
    """Host receipt fixture; no assertion of a live model or semantic accuracy."""
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_runtime.goal_verification_task import _identity
    from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
    from app.domain.task_lifecycle.agent_runtime_contract import (
        GOAL_PROTOCOL,
        build_goal_contract,
        canonical_digest,
        goal_evidence_snapshot,
        validate_goal_review,
    )
    from tests.fixtures.xiaox_goal_review import freeze_inventory

    run = AgentRun(
        user_id="71", message="写入日期" if business else "解释库存含义", status="completed"
    )
    contract = build_goal_contract(run)
    output = "已完成写入日期" if business else "库存是企业持有的可供使用或出售的物品。"
    rows = []
    if business:
        from tests.test_domain.test_agent_runtime_contract import _batch_write_row

        rows = [{"call_id": "original-call", **_batch_write_row("original-child", 1)}]
    run.metadata.update(
        runtime_goal_contract=contract,
        runtime_goal_digest=contract["digest"],
        xiaox_runtime={},
    )
    kind = "write" if business else "reply"
    inventory = freeze_inventory(run, [{"source": run.message, "kind": kind}])
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in rows}
    contract = run.metadata["runtime_goal_contract"]
    snapshot = goal_evidence_snapshot(contract, rows, output)
    raw = {
        "goals": [
            {
                "goal_id": inventory["goals"][0]["goal_id"],
                "source_id": "request",
                "source": run.message,
                "kind": kind,
                "status": "satisfied",
                "evidence_ids": ["original-child" if business else "response"],
                "reason": "答复解释了原问题",
            }
        ],
        "violations": [],
        "uncovered_sources": [],
        "feedback": "",
    }
    review, errors = validate_goal_review(raw, contract, snapshot, output)
    assert errors == []
    report = {
        "protocol": GOAL_PROTOCOL,
        "goal_digest": contract["digest"],
        "evidence_digest": snapshot["digest"],
        "response_digest": canonical_digest(output),
        "verifier_version": VERIFIER_VERSION,
        "status": "verified",
        "accepted": True,
        "review": review,
    }
    report["report_digest"] = canonical_digest(report)
    job = {
        **_identity(run, rows, output),
        "state": "verified",
        "output": output,
        "report_digest": report["report_digest"],
    }
    run.metadata[JOB_KEY] = job
    run.metadata["runtime_goal_verification"] = report
    run.metadata["xiaox_runtime"]["model_requests"].update(
        {
            "verifier-original": {
                "state": "completed",
                "purpose": "verification",
                "verification_job_id": job["job_id"],
                "verification_input_digest": job["input_digest"],
                "verification_version": VERIFIER_VERSION,
                "verification_response": review,
                "verification_response_digest": canonical_digest(review),
            }
        }
    )
    assessment = {
        "protocol": "xcmax.task-complexity.v1",
        "run_id": run.run_id,
        "goal_digest": contract["digest"],
        "status": "assessed",
        "level": "C1" if business else "C0",
        "strategy": "single_tool" if business else "direct_answer",
        "assessment_id": "original-assessment",
        "policy_version": "001.1",
    }
    run.metadata["task_complexity"] = assessment
    run.add_event(
        "runtime.complexity.assessed", "识别已保存", {"assessment": copy.deepcopy(assessment)}
    )
    run.final_output = {"output": output}
    return run


def test_complexity_feedback_preserves_original_receipt_without_inventing_correct_label(
    monkeypatch,
):
    observations = []
    monkeypatch.setattr(
        "app.neuro_bus.routing.routing_log.append_routing_decision",
        lambda **kw: observations.append(kw),
    )
    run = _classified_runtime()
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    knowledge = RunKnowledge(repository)
    previous = repository.get(run.run_id)
    feedback = knowledge.observe_complexity_outcome_for(run)
    assert feedback["status"] == "observed"
    assert feedback["classification_verdict"] == "unlabelled"
    assert feedback["goal_success"] is True
    assert feedback["business_success"] is None and feedback["verification_mode"] == "reply"
    assert feedback["run_id"] == run.run_id
    assert feedback["assessment_id"] == "original-assessment"
    assert feedback["online_label_update"] is False
    assert observations[0]["reward"] is None and observations[0]["features"] == []
    assert observations[0]["success"] is None
    assert knowledge.observe_complexity_outcome_for(run) == feedback
    assert len(observations) == 1
    assert repository.save_if_unchanged(run, previous)
    restarted = repository.get(run.run_id)
    assert knowledge.observe_complexity_outcome_for(restarted) == feedback
    assert len(observations) == 1


def test_complexity_observation_preserves_business_evidence_and_rejects_changed_receipt():
    from app.application.agent_orchestrator.run_knowledge import complexity_outcome_projection

    run = _classified_runtime(business=True)
    report = complexity_outcome_projection(run)
    assert report["status"] == "observed" and report["business_success"] is True
    assert report["verification_mode"] == "business"
    run.metadata["xiaox_runtime"]["calls"]["original-call"]["receipt"]["verified"] = False
    assert complexity_outcome_projection(run)["status"] == "blocked"


@pytest.mark.parametrize(
    "broken",
    [
        "uncommitted",
        "uncommitted_output",
        "goal",
        "assessment",
        "event",
        "job",
        "job_input",
        "review",
        "missing_model",
        "foreign_model",
        "unknown_model",
        "failed",
        "unclassified",
    ],
)
def test_complexity_feedback_requires_original_committed_independent_evidence(monkeypatch, broken):
    from app.application.agent_runtime.verification_budget import JOB_KEY

    observations = []
    monkeypatch.setattr(
        "app.neuro_bus.routing.routing_log.append_routing_decision",
        lambda **kw: observations.append(kw),
    )
    run = _classified_runtime()
    if broken == "goal":
        run.metadata["runtime_goal_contract"]["request"]["text"] = "forged"
    elif broken == "assessment":
        run.metadata["task_complexity"]["level"] = "C5"
    elif broken == "event":
        run.events = []
    elif broken == "job":
        run.metadata[JOB_KEY]["report_digest"] = "0" * 64
    elif broken == "job_input":
        run.metadata[JOB_KEY]["input_digest"] = "0" * 64
    elif broken == "review":
        run.metadata["runtime_goal_verification"]["review"]["goals"][0]["source"] = "forged"
    elif broken == "missing_model":
        run.metadata["xiaox_runtime"]["model_requests"] = {}
    elif broken == "foreign_model":
        run.metadata["xiaox_runtime"]["model_requests"]["verifier-original"][
            "verification_job_id"
        ] = "foreign"
    elif broken == "unknown_model":
        run.metadata["xiaox_runtime"]["model_requests"]["verifier-original"]["state"] = "unknown"
    elif broken == "failed":
        run.status = "failed"
    elif broken == "unclassified":
        run.metadata["task_complexity"]["status"] = "unknown"
    repository = InMemoryAgentRunRepository()
    if broken != "uncommitted":
        repository.save(run)
    if broken == "uncommitted_output":
        run.final_output["output"] = "a different, unverified answer"
    result = RunKnowledge(repository).observe_complexity_outcome_for(run)
    assert result["status"] == "blocked"
    assert not observations
    assert "task_complexity_feedback" not in run.metadata


def test_complexity_observation_failure_preserves_original_task_and_can_retry(monkeypatch):
    def unavailable(**_kw):
        raise OSError("observation sink unavailable")

    monkeypatch.setattr("app.neuro_bus.routing.routing_log.append_routing_decision", unavailable)
    run = _classified_runtime()
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    before = copy.deepcopy(run.final_output)
    result = RunKnowledge(repository).observe_complexity_outcome_for(run)
    assert result == {"status": "blocked", "reason": "observation_export_unavailable"}
    assert run.status == "completed" and run.final_output == before
    assert "task_complexity_feedback" not in run.metadata
