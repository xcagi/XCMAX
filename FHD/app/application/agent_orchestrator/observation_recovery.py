"""Bounded readback of original receipts on the existing dispatcher observer.

The pending acknowledgement lives beside the original run, not in a second
queue. Only a successful snapshot CAS acknowledges a recovered observation.
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Any

from sqlalchemy import JSON, Float, case, cast, func, or_

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.domain.task_lifecycle.observation_recovery_policy import (
    PENDING,
    RECOVERY,
    next_recovery_delay,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _pending_query(db):
    column = AgentRunRecord.payload_json
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        payload = case((func.json_valid(column) == 1, column), else_="{}")
        pending = func.json_extract(payload, f"$.metadata.{PENDING}") == 1
        retry_at = func.json_extract(payload, f"$.metadata.{RECOVERY}.next_attempt_at")
    elif dialect == "postgresql":
        payload = cast(case((func.pg_input_is_valid(column, "jsonb"), column), else_="{}"), JSON)
        pending = func.json_extract_path_text(payload, "metadata", PENDING) == "true"
        retry_at = cast(
            func.json_extract_path_text(payload, "metadata", RECOVERY, "next_attempt_at"), Float
        )
    else:
        raise ValueError("observation recovery requires SQLite or PostgreSQL")
    return db.query(AgentRunRecord).filter(pending), retry_at


def reconcile_pending_observations(
    *, repository, limit: int = 50, now: float | None = None, stopped=None
) -> dict[str, Any]:
    """Repair receipt projections without invoking tools or changing task state."""
    from app.application.agent_orchestrator.observation_contract import (
        missing_tool_observations,
        recover_tool_observations,
    )

    result: dict[str, Any] = {"recovered": 0, "pending": 0, "conflicts": 0, "errors": 0}
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return {**result, "status": "not_durable"}
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    current = time.time() if now is None else float(now)
    repository._ensure_schema()
    SQLAlchemyTaskExecutionRepository(session_factory=repository._session_factory)._ensure_schema()
    with repository.transaction(read_only=True) as db:
        query, retry_at = _pending_query(db)
        result["pending"] = query.count()
        rows = (
            query.outerjoin(
                AgentTaskExecutionRecord,
                AgentTaskExecutionRecord.run_id == AgentRunRecord.run_id,
            )
            .filter(
                func.coalesce(retry_at, 0) <= current,
                or_(
                    AgentTaskExecutionRecord.run_id.is_(None),
                    (
                        (func.coalesce(AgentTaskExecutionRecord.lease_owner, "") == "")
                        & (func.coalesce(AgentTaskExecutionRecord.lease_expires_at, "") == "")
                    ),
                ),
            )
            .order_by(AgentRunRecord.updated_at, AgentRunRecord.run_id)
            .limit(max(1, min(int(limit), 100)))
        )
        candidates = []
        for row in rows:
            try:
                run = repository._record_to_run(row)
            except (ValueError, TypeError, KeyError):
                result["errors"] += 1
                continue
            if run is not None:
                candidates.append(run)
    for previous in candidates:
        if stopped is not None and stopped():
            break
        run = copy.deepcopy(previous)
        recovery = dict(run.metadata.get(RECOVERY) or {})
        attempts = max(0, int(recovery.get("attempts") or 0)) + 1
        try:
            count = recover_tool_observations(run)
            missing = missing_tool_observations(run)
            for call in run.tool_calls:
                if call.call_id not in missing:
                    call.metadata.pop("observation_pending", None)
            recovery.update(attempts=attempts, last_attempt_at=current)
            if missing:
                recovery.update(
                    next_attempt_at=current + next_recovery_delay(attempts),
                    error="original_receipt_unavailable",
                )
            else:
                run.metadata.pop(PENDING, None)
                recovery.update(next_attempt_at=0, last_success_at=current, error="")
            run.metadata[RECOVERY] = recovery
            if not repository.save_if_unchanged(run, previous):
                result["conflicts"] += 1
                continue
            result["recovered"] += count
            if not missing:
                result["pending"] = max(0, result["pending"] - 1)
        except RECOVERABLE_ERRORS as exc:
            # Retain the original durable pending flag on every failed write.
            # Do not export business receipt contents in operational logs.
            result["errors"] += 1
            logger.warning("original observation readback pending (%s)", type(exc).__name__)
            failed = copy.deepcopy(previous)
            failed.metadata[RECOVERY] = {
                **recovery,
                "attempts": attempts,
                "last_attempt_at": current,
                "next_attempt_at": current + next_recovery_delay(attempts),
                "error": type(exc).__name__,
            }
            try:
                repository.save_if_unchanged(failed, previous)
            except RECOVERABLE_ERRORS:
                logger.warning("observation retry acknowledgement remains uncommitted")
    result["status"] = "pending" if result["pending"] or result["errors"] else "ok"
    return result
