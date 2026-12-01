"""Freeze pristine historical SQL children without reidentifying or replaying them.

This is a narrow data migration of the original run row. Ordinary saves cannot
add a contract; any previous execution, effect receipt or live claim is retained
as historical evidence and requires its existing recovery path instead.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.subtask_contracts import (
    CONTRACT_KEY,
    check_subtask_execution,
    prepare_subtask_contract,
)
from app.application.agent_orchestrator.task_context import task_context_of
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError, validate_contract


def _unsafe() -> SubtaskContractError:
    return SubtaskContractError(
        "subtask_migration_unsafe", "原子任务已有执行、未知效果或存续租约，不能补造执行合同"
    )


def _require_pristine(run: AgentRun) -> None:
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation

    control_output = any(
        (step.tool_id, step.action, step.status) == ("clarify", "ask", "waiting_user")
        and step.output.get("requires_confirmation") is True
        and run.final_output == {"clarification": {"step_id": step.step_id, **step.output}}
        for step in run.steps
    )
    if (
        run.status not in {"queued", "waiting_user"}
        or requires_retry_reconciliation(run)
        or run.tool_calls
        or run.llm_calls
        or run.retrieval_calls
        or run.artifacts
        or run.memory_references
        or (run.final_output and not control_output)
        or run.metadata.get("child_results")
        or run.metadata.get("subtask_contract_history")
        or run.metadata.get("subtask_contract_migration")
        or any(
            run.metadata.get(key) not in (None, 0)
            for key in ("ai_cost_units_total", "cost_units_total")
        )
        or any((run.metadata.get(key) or {}).get("started_at") for key in ("execution", "dispatch"))
        or (run.metadata.get("execution") or {}).get("state") == "active"
        or (run.metadata.get("dispatch") or {}).get("state") == "running"
        or run.metadata.get("stream_tool_audit")
        or any(
            (run.metadata.get("xiaox_runtime") or {}).get(key)
            for key in ("calls", "model_requests")
        )
        or any(
            step.status not in {"pending", "waiting_user"}
            or step.attempt_count
            or step.started_at
            or step.finished_at
            or step.duration_ms
            or step.observations
            or step.repair_history
            or (step.output and (step.tool_id, step.action) != ("clarify", "ask"))
            for step in run.steps
        )
        or any(
            event.event_type.startswith(("tool.", "llm.", "runtime.model.")) for event in run.events
        )
    ):
        raise _unsafe()


def _require_no_claim_or_effect(db: Any, run: AgentRun) -> None:
    from sqlalchemy import inspect

    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.db.models.agent_business_action import AgentBusinessActionRecord
    from app.domain.task_lifecycle.control import SessionBook

    run_id = run.run_id
    if SessionBook(db).get("agent", tenant_id_of_run(run), run_id).get("effects"):
        raise _unsafe()
    queue = (
        db.query(AgentTaskExecutionRecord)
        .filter_by(run_id=run_id)
        .with_for_update(skip_locked=True)
        .one_or_none()
    )
    if queue is None:
        if db.query(AgentTaskExecutionRecord.run_id).filter_by(run_id=run_id).first():
            raise _unsafe()
    elif (
        queue.state not in {"queued", "waiting_user", "waiting_input", "waiting_approval"}
        or queue.execution_count
        or queue.recovery_count
        or queue.lease_owner
        or queue.lease_expires_at
        or queue.heartbeat_at
        or queue.finished_at
    ):
        raise _unsafe()
    if inspect(db.connection()).has_table(AgentBusinessActionRecord.__tablename__) and (
        db.query(AgentBusinessActionRecord.action_key).filter_by(run_id=run_id).first()
    ):
        raise _unsafe()


def _require_original_task(db: Any, run: AgentRun) -> None:
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.db.models.agent import AgentTaskRecord

    task = task_context_of(run)
    record = (
        db.query(AgentTaskRecord)
        .filter_by(tenant_id=tenant_id_of_run(run), user_id=run.user_id, task_id=task["task_id"])
        .one_or_none()
    )
    if (
        record is None
        or record.active_run_id != run.run_id
        or record.root_run_id != task["root_run_id"]
    ):
        raise SubtaskContractError("subtask_migration_identity", "原任务账本身份或当前执行已经变化")


def _require_pristine_projection(projection: Any, run: AgentRun) -> None:
    """A contradictory parent receipt is original evidence, never disposable cache."""
    if projection is None:
        return
    context = run.metadata.get("runtime_context") or {}
    task = task_context_of(run)
    identities = {
        "run_id": run.run_id,
        "task_id": task["task_id"],
        "parent_run_id": context.get("parent_run_id"),
        "parent_task_id": context.get("parent_task_id"),
        "tenant_id": str(context.get("tenant_id") or ""),
        "user_id": run.user_id,
        "mod_id": str(context.get("mod_id") or ""),
        "employee_id": context.get("employee_id"),
    }
    if (
        not isinstance(projection, dict)
        or projection.get("status")
        not in {"queued", "waiting_user", "waiting_input", "waiting_approval"}
        or projection.get("final_output") not in ({}, None, run.final_output)
        or projection.get("success")
        or projection.get("requires_reconciliation")
        or projection.get("contract_digest")
        or any(projection.get(key) not in (None, expected) for key, expected in identities.items())
    ):
        raise _unsafe()


def migrate_unstarted_subtask(repository: Any, run_id: str) -> AgentRun | None:
    """Atomically migrate one original SQL candidate; no worker/tool is invoked.

    Existing contracts and non-child runs are returned unchanged. Unsafe legacy
    evidence raises without changing any row. Call before execution or approval
    state transitions, while a historical queue row is still unclaimed.
    """
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.subtask_contract_sql import (
        _read_control,
        bind_new_subtask,
        lock_subtask_parent,
    )
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        raise SubtaskContractError("subtask_migration_storage", "合同迁移仅接受原 SQL 任务账本")
    snapshot = repository.get(run_id)
    if snapshot is None or not (snapshot.metadata.get("runtime_context") or {}).get(
        "parent_run_id"
    ):
        return snapshot
    if snapshot.metadata.get(CONTRACT_KEY):
        validate_contract(snapshot.metadata[CONTRACT_KEY])
        return snapshot
    with repository.transaction() as db:
        lock_subtask_parent(db, snapshot)
        db.query(AgentRunRecord).filter_by(run_id=run_id).update(
            {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
        )
        record = db.get(AgentRunRecord, run_id, populate_existing=True)
        current = repository._record_to_run(record) if record is not None else None
        if record is None or current is None:
            raise SubtaskContractError("subtask_migration_conflict", "原子任务已不存在")
        if current.metadata.get(CONTRACT_KEY):
            validate_contract(current.metadata[CONTRACT_KEY])
            return current
        if current.to_dict() != snapshot.to_dict():
            raise SubtaskContractError("subtask_migration_conflict", "原子任务快照已经变化")
        _require_pristine(current)
        _require_original_task(db, current)
        _require_no_claim_or_effect(db, current)
        context = current.metadata.get("runtime_context") or {}
        try:
            _bound_actor(context, session=db)
        except AgentModAuthorizationError as exc:
            raise SubtaskContractError(
                "subtask_migration_authority", "原任务身份授权已失效"
            ) from exc
        if error := AgentOrchestrator._preflight_resume_plan(current, context):
            raise SubtaskContractError("subtask_migration_plan", error)
        parent_id = context["parent_run_id"]
        old_projection = None

        def read(identity: str) -> AgentRun | None:
            nonlocal old_projection
            row = db.get(AgentRunRecord, identity, populate_existing=True)
            value = repository._record_to_run(row) if row is not None else None
            if value is not None and identity == parent_id:
                projections = value.metadata.get("child_results") or {}
                _require_pristine_projection(projections.get(run_id), current)
                old_projection = copy.deepcopy(projections.pop(run_id, None))
            return value

        migrated = copy.deepcopy(current)
        original_task = task_context_of(current)["task_id"]
        prepare_subtask_contract(migrated, read)
        if task_context_of(migrated)["task_id"] != original_task:
            raise SubtaskContractError(
                "subtask_migration_identity", "历史子任务不能通过迁移更换原身份"
            )
        check_subtask_execution(
            migrated,
            read,
            read_control=lambda identity: _read_control(db, identity),
            admitting=True,
        )
        provenance = {
            "protocol": "xcmax.subtask-migration.v1",
            "source_digest": canonical_digest(current.to_dict()),
            "source_updated_at": current.updated_at,
            "parent_projection": old_projection,
        }
        migrated.metadata["subtask_contract_migration"] = provenance
        migrated.add_event(
            "task.contract_migrated", "原未执行 SQL 子任务已补齐统一合同", provenance
        )
        # This guarded compare-and-swap is deliberately separate from ordinary
        # save. It changes only the existing row inside the parent transaction;
        # all subsequent saves again enforce the normal frozen-contract rule.
        updated = (
            db.query(AgentRunRecord)
            .filter_by(run_id=run_id, payload_json=record.payload_json)
            .update(
                {
                    AgentRunRecord.payload_json: json.dumps(migrated.to_dict(), ensure_ascii=False),
                    AgentRunRecord.updated_at: migrated.updated_at,
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            raise SubtaskContractError(
                "subtask_migration_conflict", "原子任务迁移 CAS 未获得原快照"
            )
        db.expire(record)
        bind_new_subtask(db, repository, migrated, migrating=True)
        repository.save_in_session(db, migrated)
    return repository.get(run_id)


def migrate_queued_subtasks(
    queue_repository: Any,
    *,
    run_id: str | None = None,
    tenant_id: str | None = None,
    now: str | None = None,
) -> dict[str, str]:
    """Preflight the original unclaimed candidate batch before the queue locks.

    This neither claims nor schedules work. Failures retain the original row;
    the ordinary claim predicate must still reject an uncontracted child.
    """
    from sqlalchemy import inspect, or_
    from sqlalchemy.exc import SQLAlchemyError

    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord

    current = str(now or utc_now_iso())
    with queue_repository.transaction(read_only=True) as db:
        if not inspect(db.connection()).has_table(AgentRunRecord.__tablename__):
            return {}
        query = db.query(AgentTaskExecutionRecord).filter(
            AgentTaskExecutionRecord.state == "queued",
            AgentTaskExecutionRecord.execution_count == 0,
            AgentTaskExecutionRecord.recovery_count == 0,
            or_(
                AgentTaskExecutionRecord.lease_owner.is_(None),
                AgentTaskExecutionRecord.lease_owner == "",
            ),
            AgentTaskExecutionRecord.available_at <= current,
        )
        if run_id:
            query = query.filter(AgentTaskExecutionRecord.run_id == run_id)
        if tenant_id is not None:
            query = query.filter(AgentTaskExecutionRecord.tenant_id == str(tenant_id))
        candidates = [
            row.run_id
            for row in query.order_by(
                AgentTaskExecutionRecord.priority.asc(),
                AgentTaskExecutionRecord.available_at.asc(),
                AgentTaskExecutionRecord.created_at.asc(),
                AgentTaskExecutionRecord.run_id.asc(),
            ).limit(8)
        ]
    repository = SQLAlchemyAgentRunRepository(
        session_factory=queue_repository._session_factory, auto_create=False
    )
    rejected = {}
    for identity in candidates:
        try:
            migrate_unstarted_subtask(repository, identity)
        except SubtaskContractError as exc:
            rejected[identity] = exc.code
        except (SQLAlchemyError, ValueError):
            rejected[identity] = "subtask_migration_unavailable"
    return rejected


def block_unmigrated_candidate(
    db: Any,
    repository: Any,
    candidate: Any,
    book: Any,
    migration_denials: dict[str, str],
    *,
    current: str,
    owner_id: str,
) -> bool:
    """Keep the original queue claim transaction closed to uncontracted children."""
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import remember

    saved = db.get(AgentRunRecord, candidate.run_id)
    original = _record_to_run(saved) if saved is not None else None
    adopted = bool(
        original is not None
        and any(
            event.event_type.startswith("recovery.strategy_")
            for event in original.events
        )
    )
    if (
        original is not None
        and not adopted
        and (original.metadata.get("runtime_context") or {}).get("parent_run_id")
        and not original.metadata.get("subtask_contract")
    ):
        # A candidate may arrive after the bounded migration
        # scan. No worker may claim it before its contract exists.
        # Park denied original rows so they cannot starve the queue.
        code = migration_denials.get(candidate.run_id) or (
            "subtask_migration_unsafe"
            if candidate.execution_count or candidate.recovery_count
            else ""
        )
        if code and code not in {
            "subtask_migration_unavailable",
            "subtask_migration_conflict",
        }:
            changed = (
                db.query(AgentTaskExecutionRecord)
                .filter_by(
                    run_id=candidate.run_id,
                    state="queued",
                    execution_count=candidate.execution_count,
                    updated_at=candidate.updated_at,
                )
                .update(
                    {
                        AgentTaskExecutionRecord.state: "blocked",
                        AgentTaskExecutionRecord.last_error_code: code,
                        AgentTaskExecutionRecord.updated_at: current,
                    },
                    synchronize_session=False,
                )
            )
            if changed:
                body = book.get("agent", str(candidate.tenant_id or ""), candidate.run_id)
                remember(
                    body,
                    at=current,
                    source="queued",
                    target="blocked",
                    code=code,
                    actor=owner_id,
                )
                book.put("agent", str(candidate.tenant_id or ""), candidate.run_id, body)
                if original.status == "queued":
                    from app.application.agent_orchestrator.run_sql_repository import (
                        SQLAlchemyAgentRunRepository,
                    )

                    original.status, original.error = (
                        "blocked",
                        "历史子任务合同迁移未通过，原证据已保留",
                    )
                    original.add_event(
                        "task.contract_migration_blocked",
                        original.error,
                        {"error_code": code},
                    )
                    SQLAlchemyAgentRunRepository(
                        session_factory=repository._session_factory, auto_create=False
                    ).save_in_session(db, original)
        return True
    return False
