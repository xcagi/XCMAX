"""Only pristine historical SQL children may acquire a first frozen contract."""

from __future__ import annotations

import copy
import json

import pytest

from app.application.agent_orchestrator.subtask_contract_migration import (
    migrate_queued_subtasks,
    migrate_unstarted_subtask,
)
from app.application.agent_orchestrator.subtask_contracts import prepare_subtask_contract
from app.application.agent_orchestrator.task_models import task_from_run
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError, validate_contract
from app.infrastructure.tenant_scope import tenant_scope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_subtask_contract_admission import (
    _parent,
    _start,
)
from tests.test_application.test_subtask_contract_admission import (
    admission_env as admission_env,
)


def _legacy_child(env, *, status="queued"):
    parent = _parent(env)
    child = _start(env, "legacy-unstarted", parent=parent, persist=False)
    child.metadata.pop("subtask_contract")
    child.events = [
        event for event in child.events if not event.event_type.startswith("task.contract")
    ]
    child.status = status
    if status == "waiting_user":
        child.steps[0].status = "waiting_user"
    # The pre-contract row is a historical fixture, not an application save path.
    with env.actor.factory.begin() as db:
        db.add(
            AgentRunRecord(
                run_id=child.run_id,
                user_id=child.user_id,
                status=child.status,
                intent=child.intent,
                plan_id=child.plan_id,
                message=child.message,
                payload_json=json.dumps(child.to_dict(), ensure_ascii=False),
                created_at=child.created_at,
                updated_at=child.updated_at,
            )
        )
        env.repository._save_task_record(db, task_from_run(child))
    return parent, env.repository.get(child.run_id)


def test_legacy_unexecuted_sql_child_enters_original_execution_with_same_identity(admission_env):
    env = admission_env
    parent, original = _legacy_child(env)
    original_task = original.metadata["task_context"]["task_id"]
    with tenant_scope(env.actor.tenant_id):
        result = env.runner.execute_dispatched_run(original.run_id)
    assert result.status == "completed", (result.status, result.error, result.final_output)
    contract = validate_contract(result.metadata["subtask_contract"])
    assert contract.run_id == original.run_id and contract.task_id == original_task
    assert result.metadata["subtask_contract_migration"]["source_updated_at"] == original.updated_at
    assert (
        env.repository.get(parent.run_id).metadata["child_results"][result.run_id][
            "contract_digest"
        ]
        == contract.digest
    )
    assert len(env.invocations) == 1


def test_ordinary_save_cannot_claim_a_legacy_contract_migration(admission_env):
    env = admission_env
    _parent_run, original = _legacy_child(env)
    candidate = copy.deepcopy(original)
    prepare_subtask_contract(candidate, env.repository.get)
    with pytest.raises(SubtaskContractError) as denied:
        env.repository.save(candidate)
    assert denied.value.code == "subtask_migration_required"
    assert env.repository.get(original.run_id).to_dict() == original.to_dict()


def _store_historical_run(env, run):
    """Inject a pre-contract snapshot without opening a new application write path."""
    with env.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run.run_id)
        row.status = run.status
        row.payload_json = json.dumps(run.to_dict(), ensure_ascii=False)
        row.updated_at = run.updated_at


@pytest.mark.parametrize("status", ["queued", "waiting_user"])
def test_migration_preserves_legacy_projection_and_is_idempotent(admission_env, status):
    from app.application.agent_orchestrator.run_audit_scope import attach_child_result

    env = admission_env
    parent, original = _legacy_child(env, status=status)
    assert attach_child_result(parent, original)
    old_projection = copy.deepcopy(parent.metadata["child_results"][original.run_id])
    env.repository.save(parent)
    if status == "waiting_user":
        env.queue.enqueue_waiting_approval(original, approver=original.user_id)
    migrated = env.repository.get_for_execution(original.run_id)
    assert migrated.status == status
    assert migrated.run_id == original.run_id
    assert migrated.metadata["task_context"] == original.metadata["task_context"]

    def _content(event):
        # The migration commit assigns the durable event order; the legacy
        # projection content must otherwise stay identical.
        payload = event.to_dict()
        payload.pop("sequence", None)
        return payload

    assert [_content(event) for event in migrated.events[: len(original.events)]] == [
        _content(event) for event in original.events
    ]
    proof = migrated.metadata["subtask_contract_migration"]
    assert proof["parent_projection"] == old_projection
    assert proof["source_digest"] == canonical_digest(original.to_dict())
    parent_after = env.repository.get(parent.run_id).to_dict()
    assert (
        migrate_unstarted_subtask(env.repository, original.run_id).to_dict() == migrated.to_dict()
    )
    assert env.repository.get(parent.run_id).to_dict() == parent_after
    if status == "waiting_user":
        assert env.queue.get(original.run_id).state == "waiting_approval"
    assert env.invocations == []


def test_migration_child_cas_and_parent_registration_rollback_together(admission_env, monkeypatch):
    env = admission_env
    parent, original = _legacy_child(env)
    before_parent = parent.to_dict()
    save_task = env.repository._save_task_record
    reached = []

    def fail_after_both_original_rows_changed(db, task):
        if task.task_id == original.metadata["task_context"]["task_id"]:
            child = env.repository._record_to_run(db.get(AgentRunRecord, original.run_id))
            parent_row = env.repository._record_to_run(db.get(AgentRunRecord, parent.run_id))
            assert child.metadata["subtask_contract"]["run_id"] == original.run_id
            assert (
                parent_row.metadata["child_results"][original.run_id]["contract_digest"]
                == child.metadata["subtask_contract"]["digest"]
            )
            reached.append(original.run_id)
            raise ValueError("injected migration failure after both original rows")
        return save_task(db, task)

    monkeypatch.setattr(env.repository, "_save_task_record", fail_after_both_original_rows_changed)
    with pytest.raises(ValueError, match="injected migration failure"):
        migrate_unstarted_subtask(env.repository, original.run_id)
    assert reached == [original.run_id]
    assert env.repository.get(original.run_id).to_dict() == original.to_dict()
    assert env.repository.get(parent.run_id).to_dict() == before_parent


def _historical_fault(env, parent, run, fault):
    from app.application.agent_orchestrator.run_models import AgentArtifact, LLMCall, ToolCall
    from app.domain.task_lifecycle.control import SessionBook

    step = run.steps[0]
    if fault == "tool_call":
        run.tool_calls.append(ToolCall(step.step_id, step.node_id, step.tool_id, step.action))
    elif fault == "llm_call":
        run.llm_calls.append(LLMCall(model="original-model"))
    elif fault == "artifact":
        run.artifacts.append(AgentArtifact(artifact_type="original-evidence"))
    elif fault == "unknown_effect":
        run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    elif fault == "started_step":
        step.attempt_count = 1
    elif fault == "budget_spent":
        run.metadata["ai_cost_units_total"] = 1
    elif fault in {"live_queue", "previous_claim"}:
        env.queue.enqueue(run)
        with env.actor.factory.begin() as db:
            row = db.get(AgentTaskExecutionRecord, run.run_id)
            row.execution_count = 1
            if fault == "live_queue":
                row.state = "running"
                row.lease_owner = "existing-worker"
                row.lease_expires_at = "2099-01-01T00:00:00+00:00"
    elif fault == "lifecycle_effect":
        with env.actor.factory.begin() as db:
            book = SessionBook(db)
            body = book.get("agent", str(env.actor.tenant_id), run.run_id)
            body["effects"] = [{"effect_id": "original-write", "state": "unknown"}]
            book.put("agent", str(env.actor.tenant_id), run.run_id, body)
    elif fault == "business_receipt":
        from app.db.models.agent_business_action import AgentBusinessActionRecord

        AgentBusinessActionRecord.__table__.create(env.actor.factory.kw["bind"], checkfirst=True)
        with env.actor.factory.begin() as db:
            db.add(
                AgentBusinessActionRecord(
                    action_key="historical-action",
                    tenant_id=str(env.actor.tenant_id),
                    mod_id="",
                    business_action_id="original-write",
                    tool_id=step.tool_id,
                    action=step.action,
                    user_id=run.user_id,
                    fingerprint="original-input",
                    owner="old-worker",
                    run_id=run.run_id,
                    state="unknown",
                    receipt_json="{}",
                    created_at=run.created_at,
                    updated_at=run.updated_at,
                )
            )
    elif fault in {"parent_receipt_unknown", "parent_receipt_identity"}:
        from app.application.agent_orchestrator.run_audit_scope import attach_child_result

        assert attach_child_result(parent, run)
        receipt = parent.metadata["child_results"][run.run_id]
        if fault == "parent_receipt_unknown":
            receipt["status"] = "unknown"
        else:
            receipt["task_id"] = "other-historical-task"
        env.repository.save(parent)
    elif fault == "parent_cancel":
        parent.status = "cancelled"
        env.repository.save(parent)
    elif fault == "plan_drift":
        step.params = {"account_id": 77}
    elif fault == "revoked_permission":
        from app.db.models.permission import Role

        with env.actor.factory.begin() as db:
            db.query(Role).filter_by(name="user").one().permissions = []
    elif fault == "task_superseded":
        with env.actor.factory.begin() as db:
            db.query(AgentTaskRecord).filter_by(
                task_id=run.metadata["task_context"]["task_id"]
            ).one().active_run_id = "newer-original-run"
    elif fault == "authority_missing":
        run.metadata["runtime_context"].pop("_actor_authorization")
    else:
        raise AssertionError(f"unsupported fault: {fault}")
    _store_historical_run(env, run)


@pytest.mark.parametrize(
    "fault, code",
    [
        ("tool_call", "subtask_migration_unsafe"),
        ("llm_call", "subtask_migration_unsafe"),
        ("artifact", "subtask_migration_unsafe"),
        ("unknown_effect", "subtask_migration_unsafe"),
        ("started_step", "subtask_migration_unsafe"),
        ("budget_spent", "subtask_migration_unsafe"),
        ("live_queue", "subtask_migration_unsafe"),
        ("previous_claim", "subtask_migration_unsafe"),
        ("lifecycle_effect", "subtask_migration_unsafe"),
        ("business_receipt", "subtask_migration_unsafe"),
        ("parent_receipt_unknown", "subtask_migration_unsafe"),
        ("parent_receipt_identity", "subtask_migration_unsafe"),
        ("parent_cancel", "subtask_parent_stopped"),
        ("plan_drift", "subtask_migration_plan"),
        ("revoked_permission", "subtask_migration_plan"),
        ("task_superseded", "subtask_migration_identity"),
        ("authority_missing", "subtask_migration_authority"),
    ],
)
def test_migration_preserves_unsafe_original_sql_evidence(admission_env, fault, code):
    env = admission_env
    parent, original = _legacy_child(env)
    _historical_fault(env, parent, original, fault)
    before_child = env.repository.get(original.run_id).to_dict()
    before_parent = env.repository.get(parent.run_id).to_dict()
    with pytest.raises(SubtaskContractError) as denied:
        env.repository.get_for_execution(original.run_id)
    assert denied.value.code == code
    assert env.repository.get(original.run_id).to_dict() == before_child
    assert env.repository.get(parent.run_id).to_dict() == before_parent
    assert env.invocations == []


def test_original_queue_claim_freezes_pristine_legacy_child_before_first_lease(admission_env):
    env = admission_env
    parent, original = _legacy_child(env)
    env.queue.enqueue(original)
    claimed = env.queue.claim("real-worker", lease_seconds=30, run_id=original.run_id)
    assert claimed.run_id == original.run_id and claimed.execution_count == 1
    migrated = env.repository.get(original.run_id)
    contract = validate_contract(migrated.metadata["subtask_contract"])
    assert contract.run_id == original.run_id and contract.task_id == claimed.task_id
    assert (
        env.repository.get(parent.run_id).metadata["child_results"][original.run_id][
            "contract_digest"
        ]
        == contract.digest
    )
    assert env.invocations == []


@pytest.mark.parametrize("fault", ["tool_call", "previous_claim"])
def test_original_queue_does_not_claim_unsafe_legacy_child_or_erase_receipts(admission_env, fault):
    env = admission_env
    parent, original = _legacy_child(env)
    _historical_fault(env, parent, original, fault)
    if env.queue.get(original.run_id) is None:
        env.queue.enqueue(original)
    before_queue = env.queue.get(original.run_id)
    assert env.queue.claim("new-worker", lease_seconds=30, run_id=original.run_id) is None
    after = env.repository.get(original.run_id)
    queue_after = env.queue.get(original.run_id)
    assert after.status == queue_after.state == "blocked"
    assert queue_after.execution_count == before_queue.execution_count
    assert not queue_after.lease_owner
    assert after.tool_calls == original.tool_calls
    assert after.metadata == original.metadata

    def _event_content(event):
        payload = event.to_dict()
        payload.pop("sequence", None)
        return payload

    assert [_event_content(event) for event in after.events[: len(original.events)]] == [
        _event_content(event) for event in original.events
    ]
    assert "subtask_contract" not in after.metadata
    assert env.invocations == []


def test_queue_migration_preflight_respects_original_tenant_filter(admission_env):
    env = admission_env
    _parent_run, original = _legacy_child(env)
    env.queue.enqueue(original)
    assert migrate_queued_subtasks(env.queue, run_id=original.run_id, tenant_id="other") == {}
    assert env.repository.get(original.run_id).to_dict() == original.to_dict()
    assert env.queue.get(original.run_id).execution_count == 0
