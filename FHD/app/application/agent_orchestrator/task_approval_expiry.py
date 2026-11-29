"""Bind actual approval expiry to the existing queue and original run ledger."""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_execution_models import _task_id_of
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.domain.task_lifecycle.adapters import APPROVAL_STATES


def _same_execution_run(run: AgentRun | None, execution: Any) -> bool:
    return run is not None and (
        run.run_id,
        run.user_id,
        tenant_id_of_run(run),
        _task_id_of(run),
    ) == (
        execution.run_id,
        execution.user_id,
        str(execution.tenant_id or ""),
        execution.task_id,
    )


def _approval_timeout_run(
    run: AgentRun | None, execution: Any, *, current: str, requested_at: str
) -> AgentRun | None:
    """Bind the queue's actual timeout to its original run without changing execution."""
    if (
        not _same_execution_run(run, execution)
        or run is None
        or run.status != "waiting_user"
        or run.metadata.get("runtime_type") == "xiaox"
    ):
        return None
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    if run_state_dimensions(run)["approval_status"] != "pending":
        return None
    updated = copy.deepcopy(run)
    updated.metadata["approval_timeout"] = {
        "auto_approved": False,
        "at": current,
        "requested_at": requested_at,
        "task_id": execution.task_id,
        "run_id": execution.run_id,
        "execution_count": int(execution.execution_count or 0),
        "step_ids": [step.step_id for step in run.steps if step.status == "waiting_user"],
    }
    updated.add_event(
        "approval.timed_out",
        "审批已超时，原步骤未自动执行",
        dict(updated.metadata["approval_timeout"]),
    )
    return updated


def expire_sql_approvals(db: Session, book: Any, current: str, *, timeout_seconds: float) -> None:
    from sqlalchemy import inspect

    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.run_sql_repository import (
        SQLAlchemyAgentRunRepository,
    )
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import remember

    moment = datetime.fromisoformat(current.replace("Z", "+00:00"))
    has_runs: bool | None = None
    rows = (
        db.query(AgentTaskExecutionRecord)
        .filter(AgentTaskExecutionRecord.state.in_(tuple(APPROVAL_STATES)))
        .all()
    )
    connection = db.connection()
    if connection.dialect.name == "sqlite" and not getattr(
        connection.connection.driver_connection, "in_transaction", False
    ):
        # Keep the candidate snapshot unlocked so concurrent approval can
        # commit. Own the outer write transaction before SAVEPOINT to avoid
        # releasing the first savepoint committing the expiry early.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    for record in rows:
        body = book.get("agent", str(record.tenant_id or ""), str(record.run_id))
        started = str(body.get("approval_requested_at") or record.updated_at or "")
        if not started:
            continue
        age = (moment - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds()
        if age < timeout_seconds:
            continue
        # Xiaox parents park on delegated receipts, clarification or a
        # paused turn. Their child approval owns the human deadline. Read
        # the original run so rows persisted before this fix are safe too.
        # A standalone queue can exist before run storage is provisioned.
        if has_runs is None:
            has_runs = inspect(db.connection()).has_table(AgentRunRecord.__tablename__)
        # Approval commits lock run before queue. Keep that order here too;
        # the conditional queue write below fences this unlocked candidate.
        saved = (
            db.query(AgentRunRecord).filter_by(run_id=record.run_id).with_for_update().one_or_none()
            if has_runs
            else None
        )
        parent = _record_to_run(saved) if saved is not None else None
        if (
            _same_execution_run(parent, record)
            and parent is not None
            and parent.metadata.get("runtime_type") == "xiaox"
        ):
            continue
        updated = _approval_timeout_run(parent, record, current=current, requested_at=started)
        previous = str(record.state)
        # SQLite ignores FOR UPDATE. The expired snapshot must win a
        # conditional write before it can reject or replace lifecycle data.
        with db.begin_nested() as expiry:
            if (
                db.query(AgentTaskExecutionRecord)
                .filter(
                    AgentTaskExecutionRecord.run_id == record.run_id,
                    AgentTaskExecutionRecord.task_id == record.task_id,
                    AgentTaskExecutionRecord.user_id == record.user_id,
                    AgentTaskExecutionRecord.tenant_id == record.tenant_id,
                    AgentTaskExecutionRecord.state == previous,
                    AgentTaskExecutionRecord.execution_count == record.execution_count,
                    AgentTaskExecutionRecord.updated_at == record.updated_at,
                    AgentTaskExecutionRecord.lease_owner == record.lease_owner,
                    AgentTaskExecutionRecord.lease_expires_at == record.lease_expires_at,
                )
                .update(
                    {
                        AgentTaskExecutionRecord.state: "rejected",
                        AgentTaskExecutionRecord.last_error_code: "approval_timeout",
                        AgentTaskExecutionRecord.finished_at: current,
                        AgentTaskExecutionRecord.updated_at: current,
                    },
                    synchronize_session=False,
                )
                != 1
            ):
                continue
            if updated is not None and parent is not None:
                runs = SQLAlchemyAgentRunRepository(auto_create=False)
                if not runs.save_if_unchanged_in_session(db, updated, parent):
                    expiry.rollback()
                    continue
            body = book.get("agent", str(record.tenant_id or ""), str(record.run_id))
            remember(
                body,
                at=current,
                source=previous,
                target="rejected",
                code="approval_timeout",
                actor="",
            )
            book.put("agent", str(record.tenant_id or ""), str(record.run_id), body)
