"""Evidence-bound observations in the existing AgentRun SQL event ledger.

This module only reads original receipts and appends observations. It cannot
dispatch tools, settle business state, grant authority or invoke a model.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.run_events import RunEvent, events_after
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.task_context import task_context_of
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.domain.task_lifecycle.observation import PROTOCOL as PROTOCOL
from app.domain.task_lifecycle.observation import Classification as Classification
from app.domain.task_lifecycle.observation import Observation as Observation
from app.domain.task_lifecycle.observation_policy import (
    valid_observation_classification,
    valid_observation_source,
    validate_observation_ttl,
)
from app.domain.task_lifecycle.results import (
    execution_result_outcome_unknown,
    execution_result_pending_state,
    verification_supports_business_completion,
)


def _instant(value: str | None = None) -> datetime:
    instant = datetime.fromisoformat(value) if value else datetime.now(UTC)
    if instant.tzinfo is None:
        raise ValueError("observation_time_requires_timezone")
    return instant.astimezone(UTC)


def _receipt_bound(run: AgentRun, step: AgentStep, call: ToolCall) -> bool:
    from app.application.agent_orchestrator.result_verification import _binding_valid

    try:
        return bool(
            call.status in {"completed", "failed"}
            and _binding_valid(
                run,
                step,
                call,
                run.metadata.get("runtime_context") or {},
                call.metadata.get("verification_contract"),
            )
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _evidence_trust(
    run: AgentRun, refs: list[dict[str, Any]], step: AgentStep | None, call: ToolCall | None
) -> str:
    """Never turn a source-provided 'verified' field into host evidence."""
    from app.application.agent_orchestrator.result_verification import _accepted_report_valid

    for ref in refs:
        if ref.get("kind") == "run_event":
            event = next((row for row in run.events if row.event_id == ref.get("event_id")), None)
            if (
                event is not None
                and event.run_id == run.run_id
                and event.event_type != "observation.recorded"
                and ref.get("content_sha256") == canonical_hash(event.data)
            ):
                return "recorded_source_event"
        if (
            ref.get("kind") == "tool_receipt"
            and call is not None
            and step is not None
            and ref.get("call_id") == call.call_id
            and ref.get("content_sha256") == canonical_hash(call.output)
            and _receipt_bound(run, step, call)
        ):
            if _accepted_report_valid(run, step, call):
                return (
                    "independent_verification"
                    if call.metadata["verification"].get("status") == "verified"
                    else "host_contract_checked"
                )
            return "original_execution_receipt"
    return "unverified"


def record_observation(
    run: AgentRun,
    *,
    source: str,
    source_id: str,
    payload: dict[str, Any],
    classification: Classification = "unknown",
    evidence_refs: Iterable[dict[str, Any]] = (),
    step: AgentStep | None = None,
    tool_call: ToolCall | None = None,
    observed_at: str | None = None,
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    """Append once to the original run; callers commit using its existing CAS.

    A fact about a user/source event proves that the event occurred, not that
    the business assertion it contains is true. Model text remains inference.
    """
    if (
        not valid_observation_source(source)
        or not source_id
        or not valid_observation_classification(classification)
    ):
        raise ValueError("invalid_observation_source_or_classification")
    if not validate_observation_ttl(ttl_seconds):
        raise ValueError("invalid_observation_ttl")
    if step is not None and not any(item.step_id == step.step_id for item in run.steps):
        raise ValueError("observation_step_scope_mismatch")
    if tool_call is not None and (
        step is None
        or tool_call.step_id != step.step_id
        or not any(item is tool_call for item in run.tool_calls)
    ):
        raise ValueError("observation_call_scope_mismatch")
    refs = copy.deepcopy(list(evidence_refs))
    if any(ref.get("run_id", run.run_id) != run.run_id for ref in refs):
        raise ValueError("observation_evidence_scope_mismatch")
    trust = _evidence_trust(run, refs, step, tool_call)
    kind: Classification = classification
    if source == "model":
        kind, trust = "inference", "model_inference"
    elif classification == "fact" and (
        trust == "unverified"
        or (source == "tool" and trust not in {"independent_verification", "host_contract_checked"})
    ):
        kind = "unknown"
    body = copy.deepcopy(payload)
    if kind != "fact" and body.get("success") is True:
        body.update(reported_success=True, success=False, status="unknown")
    if trust != "independent_verification":
        body["business_effect_verified"] = False
    observation_id = (
        "obs_"
        + canonical_hash({"run_id": run.run_id, "source": source, "source_id": source_id})[:40]
    )
    previous = next((event for event in run.events if event.event_id == observation_id), None)
    if previous is not None:
        if (
            previous.event_type != "observation.recorded"
            or previous.data.get("payload") != body
            or previous.data.get("evidence_refs") != refs
            or previous.data.get("knowledge_kind") != kind
        ):
            raise ValueError("observation_identity_conflict")
        return {**copy.deepcopy(previous.data), "sequence": previous.sequence}
    observed = _instant(observed_at)
    task = task_context_of(run)
    observation = Observation(
        observation_id=observation_id,
        run_id=run.run_id,
        task_id=str(task["task_id"]),
        owner_id=run.user_id,
        tenant_id=tenant_id_of_run(run),
        mod_id=mod_id_of_run(run),
        turn_id=str(task.get("turn_id") or ""),
        source=source,
        source_id=source_id,
        knowledge_kind=kind,
        trust=trust,
        confidence_level={
            "independent_verification": "verified",
            "original_execution_receipt": "reported",
            "host_contract_checked": "reported",
            "recorded_source_event": "reported",
            "model_inference": "inferred",
        }.get(trust, "unknown"),
        evidence_refs=refs,
        observed_at=observed.isoformat(),
        recorded_at=datetime.now(UTC).isoformat(),
        expires_at=(observed + timedelta(seconds=ttl_seconds)).isoformat(),
        payload=body,
        step_id=step.step_id if step else "",
        call_id=tool_call.call_id if tool_call else "",
    ).to_dict()
    # Keep the existing observer/repair field names as a projection. The
    # contract controls identity and classification even if payload repeats them.
    observation = {**body, **observation}
    event = run.add_event("observation.recorded", "记录原任务观察", observation)
    event.event_id = observation_id
    if step is not None:
        actual_step = next(item for item in run.steps if item.step_id == step.step_id)
        actual_step.observations.append(copy.deepcopy(observation))
    run.metadata["observation_count"] = sum(
        item.event_type == "observation.recorded" and item.data.get("protocol") == PROTOCOL
        for item in run.events
    )
    return copy.deepcopy(observation)


def _tool_source_id(call: ToolCall) -> str:
    return (
        call.call_id
        + ":"
        + canonical_hash(
            {
                "output_sha256": call.metadata.get("verification_output_sha256"),
                "verification": call.metadata.get("verification") or {},
            }
        )
    )


def record_user_feedback(
    run: AgentRun, event: RunEvent, *, step: AgentStep | None = None
) -> dict[str, Any]:
    """Project the authenticated original answer without duplicating its text."""
    if event.run_id != run.run_id or not any(row is event for row in run.events):
        raise ValueError("user_feedback_event_scope_mismatch")
    fields = event.data.get("fields")
    if not isinstance(fields, list):
        input_data = event.data.get("input_data")
        fields = sorted(input_data) if isinstance(input_data, dict) else []
    payload = {
        "kind": "user_correction",
        "source_event_type": event.event_type,
        "fields": copy.deepcopy(fields),
        "answered_by": run.user_id,
        "business_effect_verified": False,
    }
    for key in ("target_node_id", "plan_sha256"):
        if key in event.data:
            payload[key] = event.data[key]
    return record_observation(
        run,
        source="user",
        source_id=event.event_id,
        classification="fact",
        payload=payload,
        evidence_refs=(
            {
                "kind": "run_event",
                "event_id": event.event_id,
                "content_sha256": canonical_hash(event.data),
            },
        ),
        step=step,
        observed_at=event.created_at,
    )


def record_tool_observation(
    run: AgentRun, step: AgentStep, *, tool_call: ToolCall, success: bool
) -> dict[str, Any]:
    """Reconcile the hint with the original bound receipt, not tool assertions."""
    from app.application.agent_orchestrator.result_verification import _accepted_report_valid

    bound = _receipt_bound(run, step, tool_call)
    accepted = bound and _accepted_report_valid(run, step, tool_call)
    raw = tool_call.output
    pending = execution_result_pending_state(raw) or (
        "waiting_input" if raw.get("requires_user_decision") is True and raw.get("question") else ""
    )
    uncertain = execution_result_outcome_unknown(raw, include_execution=True)
    verified_success = bool(
        accepted and raw.get("success") is True and not uncertain and not pending
    )
    status = (
        "completed" if verified_success else "unknown" if uncertain or not accepted else "failed"
    )
    if pending:
        status = pending
    refs = [
        {
            "kind": "tool_receipt",
            "run_id": run.run_id,
            "call_id": tool_call.call_id,
            "content_sha256": canonical_hash(raw),
            "contract_sha256": (tool_call.metadata.get("verification_contract") or {}).get(
                "contract_sha256"
            ),
        }
    ]
    report = tool_call.metadata.get("verification") or {}
    if report.get("report_sha256"):
        refs.append(
            {
                "kind": "verification_report",
                "run_id": run.run_id,
                "call_id": tool_call.call_id,
                "content_sha256": report["report_sha256"],
            }
        )
    return record_observation(
        run,
        source="tool",
        source_id=_tool_source_id(tool_call),
        classification="fact" if accepted and not uncertain and not pending else "unknown",
        evidence_refs=refs,
        step=step,
        tool_call=tool_call,
        observed_at=(
            str(report.get("observed_at") or "")
            if accepted and report.get("status") == "verified"
            else ""
        )
        or tool_call.finished_at
        or tool_call.started_at,
        payload={
            "node_id": step.node_id,
            "tool_id": step.tool_id,
            "action": step.action,
            "attempt_count": tool_call.metadata.get("attempt_count") or step.attempt_count,
            "success": verified_success,
            "status": status,
            "message": str(raw.get("message") or "")[:4000],
            "error": ""
            if verified_success
            else str(raw.get("error") or raw.get("error_code") or "")[:1024],
            "error_type": str(tool_call.metadata.get("error_type") or ""),
            "error_code": str(tool_call.metadata.get("error_code") or raw.get("error_code") or ""),
            "verification_status": report.get("status") or "unknown",
            "business_effect_verified": bool(
                verified_success
                and report.get("status") == "verified"
                and verification_supports_business_completion(report)
                and any(
                    (check.get("evidence") or {}).get("business_effect_verified") is True
                    or (check.get("evidence") or {}).get("business_execution_verified") is True
                    for check in report.get("checks", [])
                    if isinstance(check, dict)
                )
            ),
            "recovery_action": "read_original_receipt" if status == "unknown" else "none",
            "allowed_recovery_actions": ["read_original_receipt", "independent_verification"]
            if status != "completed"
            else [],
        },
    )


def missing_tool_observations(run: AgentRun) -> list[str]:
    observed = {
        event.data.get("source_id")
        for event in run.events
        if event.event_type == "observation.recorded" and event.data.get("protocol") == PROTOCOL
    }
    return [
        call.call_id
        for call in run.tool_calls
        if call.status in {"completed", "failed"} and _tool_source_id(call) not in observed
    ]


def recover_tool_observations(run: AgentRun) -> int:
    """Read-only receipt reconstruction; no tool dispatch or business transition."""
    missing = set(missing_tool_observations(run))
    steps = {step.step_id: step for step in run.steps}
    count = 0
    for call in run.tool_calls:
        step = steps.get(call.step_id)
        if call.call_id not in missing or step is None:
            continue
        # Failed attempts retain their own input/output after a later repair;
        # validate against a view of that original step, never its new inputs.
        original = copy.deepcopy(step)
        original.params, original.output = copy.deepcopy(call.params), copy.deepcopy(call.output)
        original.attempt_count = int(call.metadata.get("attempt_count") or step.attempt_count)
        if _receipt_bound(run, original, call):
            record_tool_observation(run, original, tool_call=call, success=False)
            count += 1
    return count


def list_observations(
    run: AgentRun, *, after_event_id: str | None = None, now: str | None = None
) -> list[dict[str, Any]]:
    """Expiry changes the view, never the stored fact or permission to replay."""
    instant = _instant(now)
    rows = []
    for event in events_after(run.run_id, run.events, after_event_id):
        if event.event_type != "observation.recorded" or event.data.get("protocol") != PROTOCOL:
            continue
        row = {**copy.deepcopy(event.data), "sequence": event.sequence}
        row["freshness"] = "expired" if _instant(row["expires_at"]) <= instant else "fresh"
        row["recollection_required"] = row["freshness"] == "expired"
        if row["recollection_required"]:
            row["knowledge_kind"] = "unknown"
            row["confidence_level"] = "unknown"
            row["observed_status"] = row.get("status")
            row["status"] = "unknown"
            row["success"] = False
            row["recovery_action"] = "read_original_receipt"
        rows.append(row)
    return rows


import logging
import time

from sqlalchemy import JSON, Float, case, cast, func, or_

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
PENDING = "observation_recovery_pending"
RECOVERY = "observation_recovery"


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
                    next_attempt_at=current + min(300, 5 * 2 ** min(attempts, 6)),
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
                "next_attempt_at": current + min(300, 5 * 2 ** min(attempts, 6)),
                "error": type(exc).__name__,
            }
            try:
                repository.save_if_unchanged(failed, previous)
            except RECOVERABLE_ERRORS:
                logger.warning("observation retry acknowledgement remains uncommitted")
    result["status"] = "pending" if result["pending"] or result["errors"] else "ok"
    return result
