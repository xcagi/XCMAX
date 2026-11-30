"""Transfer a settled assignment through the original SQL run and queue fences."""

from __future__ import annotations

import copy
import json
from typing import Any

from sqlalchemy.orm import Session

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.dispatch_admission import (
    EmployeeDispatchError,
    authorized_dispatch_contract,
    validate_dispatch_selection,
)
from app.application.agent_orchestrator.run_models import AgentRun, agent_run_from_dict, utc_now_iso

_IDENTITY_FIELDS = {"employee_id", "employee_digest", "capability_versions"}


def _ready(db: Session, run: AgentRun):
    from app.application.agent_orchestrator.resume_transaction import unresolved_effects
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.db.models.agent import AgentTaskCommandRecord, AgentTaskExecutionRecord

    queue = db.get(AgentTaskExecutionRecord, run.run_id)
    if (
        queue is None
        or queue.state not in {"queued", "blocked"}
        or run.status not in {"queued", "blocked"}
        or queue.lease_owner
        or queue.lease_expires_at
        or queue.heartbeat_at
        or requires_retry_reconciliation(run)
        or unresolved_effects(db, run)
        or db.query(AgentTaskCommandRecord)
        .filter(
            AgentTaskCommandRecord.run_id == run.run_id,
            AgentTaskCommandRecord.status == "requested",
            AgentTaskCommandRecord.action.in_(("pause", "cancel")),
        )
        .first()
    ):
        raise EmployeeDispatchError(
            "employee_reassignment_unsafe", "原任务尚未对账或执行权尚未回收，禁止重派"
        )
    if run.metadata.get("runtime_type") == "xiaox" or (
        run.metadata.get("runtime_context") or {}
    ).get("_employee_gate_contract"):
        raise EmployeeDispatchError(
            "employee_gate_reauthorization_required",
            "原 SDK 员工授权门绑定旧员工，需核对并重新授权后才能转交",
        )
    for step in run.steps:
        if step.status in {"completed", "skipped", "cancelled", "rejected"}:
            continue
        spec = get_tool_action_spec(step.tool_id, step.action)
        if (
            step.status != "pending"
            or spec is None
            or not spec.idempotent
            or not step.idempotent
            or spec.risk != "low"
            or step.risk != "low"
        ):
            raise EmployeeDispatchError(
                "employee_reassignment_approval_required",
                "剩余步骤需要原审批或结果核验，不能自动转交审批权",
            )
    return queue


def _replacement(
    run: AgentRun, contract: dict | None, selection: dict | None, execution_count: int
):
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
    from app.application.agent_orchestrator.run_knowledge import build_employee_dispatch_decision

    original = run.metadata.get("dispatch_contract")
    if (
        not isinstance(original, dict)
        or not isinstance(contract, dict)
        or {key: value for key, value in original.items() if key not in _IDENTITY_FIELDS}
        != {key: value for key, value in contract.items() if key not in _IDENTITY_FIELDS}
    ):
        raise EmployeeDispatchError(
            "employee_reassignment_scope_changed", "重派只能更换合格员工，不能更改原任务合同"
        )
    candidate = copy.deepcopy(run)
    context = candidate.metadata["runtime_context"]
    context["employee_id"] = contract.get("employee_id")
    replacement = authorized_dispatch_contract(candidate, contract)
    validate_dispatch_selection(replacement, selection)
    candidate.metadata["dispatch_contract"] = replacement
    if "dispatch_contract" in context:
        context["dispatch_contract"] = copy.deepcopy(replacement)
    if "dispatch_selection" in context:
        context["dispatch_selection"] = copy.deepcopy(selection)
    candidate.metadata["dispatch_decision"] = build_employee_dispatch_decision(
        candidate,
        employee_id=replacement["employee_id"],
        capability_versions=replacement["capability_versions"],
        selection=selection,
        contract_digest=canonical_hash(replacement),
    )
    if "execution_authorization_scope" in candidate.metadata:
        scope = dict(context)
        if not isinstance(scope.get("_actor_authorization"), dict):
            scope["user_id"] = run.user_id
        candidate.metadata["execution_authorization_scope"] = authorization_scope_hash(scope)
    history = list(run.metadata.get("dispatch_history") or [])
    history.append(
        {
            "epoch": len(history) + 1,
            "previous_snapshot_sha256": canonical_hash(run.to_dict()),
            "execution_count": execution_count,
            "contract": copy.deepcopy(original),
            "decision": copy.deepcopy(run.metadata.get("dispatch_decision")),
        }
    )
    candidate.metadata["dispatch_history"] = history
    candidate.status, candidate.error = "queued", ""
    candidate.add_event(
        "dispatch.reassigned",
        "原任务已对账并回收执行权，剩余工作转交已授权员工",
        {
            "epoch": len(history) + 1,
            "previous_employee_id": original["employee_id"],
            "employee_id": replacement["employee_id"],
            "execution_count": execution_count,
        },
    )
    return candidate


def validate_dispatch_reassignment(db: Session, run: AgentRun, previous: AgentRun | None) -> None:
    """Reject arbitrary edits even if a caller requests the explicit transfer seam."""
    if previous is None:
        raise EmployeeDispatchError("employee_reassignment_unsafe", "重派必须绑定已有原任务")
    queue = _ready(db, previous)
    from app.db.models.agent import AgentTaskExecutionRecord

    # Even the explicit repository seam must own the original, stopped queue
    # generation; a caller-provided flag is not execution authority.
    if (
        db.query(AgentTaskExecutionRecord)
        .filter(
            AgentTaskExecutionRecord.run_id == previous.run_id,
            AgentTaskExecutionRecord.state == queue.state,
            AgentTaskExecutionRecord.execution_count == queue.execution_count,
            AgentTaskExecutionRecord.lease_owner == queue.lease_owner,
            AgentTaskExecutionRecord.lease_expires_at == queue.lease_expires_at,
            AgentTaskExecutionRecord.heartbeat_at == queue.heartbeat_at,
        )
        .update({AgentTaskExecutionRecord.updated_at: queue.updated_at}, synchronize_session=False)
        != 1
    ):
        raise EmployeeDispatchError("employee_reassignment_unsafe", "原任务执行代际已变化")
    expected = _replacement(
        previous,
        run.metadata.get("dispatch_contract"),
        (run.metadata.get("dispatch_decision") or {}).get("selection"),
        int(queue.execution_count),
    )
    # Event identity/time are generated by the admitted transfer, not execution facts.
    proposed, allowed = run.to_dict(), expected.to_dict()
    proposed.pop("updated_at")
    allowed.pop("updated_at")
    events, expected_events = proposed.pop("events"), allowed.pop("events")
    if (
        len(events) != len(previous.events) + 1
        or events[:-1] != [event.to_dict() for event in previous.events]
        or events[-1].get("event_type") != expected_events[-1].get("event_type")
        or events[-1].get("data") != expected_events[-1].get("data")
    ):
        raise EmployeeDispatchError("employee_reassignment_unsafe", "原任务事件不可被重派改写")
    if proposed != allowed:
        raise EmployeeDispatchError("employee_reassignment_unsafe", "重派不可修改原任务和执行回执")


def reassign_employee(
    queue: Any,
    run_repository: Any,
    run_id: str,
    *,
    expected_execution_count: int,
    expected_contract_digest: str,
    replacement_contract: dict[str, Any],
    selection: dict[str, Any] | None = None,
) -> AgentRun | None:
    from app.application.agent_orchestrator.worker_repository import assert_shared_task_storage
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import SessionBook, remember

    assert_shared_task_storage(run_repository, queue)
    if type(expected_execution_count) is not int or expected_execution_count < 0:
        return None
    with queue.transaction() as db:
        # Unleased queue ownership and the original generation are fenced before
        # touching either the run or its historical assignment receipts.
        row = db.get(AgentTaskExecutionRecord, run_id)
        if (
            row is None
            or row.state not in {"queued", "blocked"}
            or row.execution_count != expected_execution_count
            or row.lease_owner
            or row.lease_expires_at
            or row.heartbeat_at
        ):
            return None
        if (
            db.query(AgentTaskExecutionRecord)
            .filter(
                AgentTaskExecutionRecord.run_id == run_id,
                AgentTaskExecutionRecord.state == row.state,
                AgentTaskExecutionRecord.execution_count == expected_execution_count,
                AgentTaskExecutionRecord.lease_owner == row.lease_owner,
                AgentTaskExecutionRecord.lease_expires_at == row.lease_expires_at,
            )
            .update(
                {AgentTaskExecutionRecord.updated_at: row.updated_at}, synchronize_session=False
            )
            != 1
        ):
            return None
        saved = db.get(AgentRunRecord, run_id)
        if saved is None:
            return None
        previous = agent_run_from_dict(json.loads(saved.payload_json))
        if canonical_hash(previous.metadata.get("dispatch_contract")) != expected_contract_digest:
            return None
        _ready(db, previous)
        run = _replacement(previous, replacement_contract, selection, expected_execution_count)
        if not run_repository.save_if_unchanged_in_session(
            db, run, previous, allow_dispatch_reassignment=True
        ):
            return None
        now = utc_now_iso()
        book = SessionBook(db)
        body = book.get("agent", str(row.tenant_id or ""), run_id)
        remember(
            body, at=now, source=row.state, target="queued", code="employee_reassigned", actor=""
        )
        book.put("agent", str(row.tenant_id or ""), run_id, body)
        queue.enqueue_in_session(db, run, requested_by=str(row.requested_by or ""))
    stored = run_repository.get(run_id)
    return stored if isinstance(stored, AgentRun) else None


def recover_employee_assignments(
    *, repository, queue, stopped=lambda: False, cursor=None, limit=20
) -> int:
    """One bounded pass in the existing dispatcher recovery scan; never an execution loop."""
    from sqlalchemy import and_, or_

    from app.application.agent_orchestrator.dispatch_admission import employee_capacity_snapshot
    from app.application.agent_orchestrator.run_knowledge import employee_performance
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.capability_catalog import available_employees
    from app.application.group_chat.dispatch_targeting import (
        DispatchPlan,
        DispatchRequirement,
        DispatchTargeting,
    )
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return 0
    eligible_errors = (
        "employee_authority_changed",
        "employee_unavailable",
        "employee_tool_revoked",
        "employee_qualification_changed",
    )
    with queue.transaction(read_only=True) as db:
        query = (
            db.query(AgentRunRecord, AgentTaskExecutionRecord)
            .join(
                AgentTaskExecutionRecord, AgentTaskExecutionRecord.run_id == AgentRunRecord.run_id
            )
            .filter(
                AgentTaskExecutionRecord.state == "blocked",
                AgentTaskExecutionRecord.last_error_code.in_(eligible_errors),
            )
        )
        if cursor:
            query = query.filter(
                or_(
                    AgentTaskExecutionRecord.updated_at > cursor["updated_at"],
                    and_(
                        AgentTaskExecutionRecord.updated_at == cursor["updated_at"],
                        AgentTaskExecutionRecord.run_id > cursor["run_id"],
                    ),
                )
            )
        rows = [
            (repository._record_to_run(run), queue._to_model(execution))
            for run, execution in query.order_by(
                AgentTaskExecutionRecord.updated_at, AgentTaskExecutionRecord.run_id
            )
            .limit(max(1, min(100, int(limit))))
            .all()
        ]
    if not rows and cursor is not None:
        cursor.clear()
    recovered = 0
    for original, execution in rows:
        if stopped():
            break
        if cursor is not None:
            cursor.update(updated_at=execution.updated_at, run_id=execution.run_id)
        if original is None or not original.metadata.get("dispatch_contract"):
            continue
        try:
            with queue.transaction(read_only=True) as db:
                _ready(db, original)
            contract = original.metadata["dispatch_contract"]
            requirement = contract.get("requirements") or {}
            if not requirement.get("capability_ids"):
                raise EmployeeDispatchError(
                    "employee_reassignment_semantic_evidence_required",
                    "原合同没有可重新匹配的专业能力证据，需要重新理解原需求",
                )
            need = DispatchRequirement.model_validate(requirement)
            context = original.metadata.get("runtime_context") or {}
            candidates = available_employees(context, probe_health=False)
            snapshots = employee_capacity_snapshot(context, candidates, queue=queue)
            versions = {
                row["employee_id"]: {
                    **{key: str(row.get("version") or "") for key in need.capability_ids},
                    str(row.get("capability_id") or f"employee.{row['employee_id']}.execute"): str(
                        row.get("contract_digest") or ""
                    ),
                }
                for row in candidates
            }
            performance = employee_performance(
                repository,
                user_id=original.user_id,
                tenant_id=tenant_id_of_run(original),
                mod_id=mod_id_of_run(original),
                candidate_ids=set(versions),
                capability_ids=need.capability_ids,
                capability_versions=versions,
            )
            for row in candidates:
                row["capacity"] = snapshots.get(row["employee_id"], {})
                row["performance"] = performance.get(row["employee_id"], {})
            # Dependencies remain frozen on the original contract. Selection is
            # only for this settled node, not a new parent task or graph.
            isolated = need.model_copy(update={"depends_on": []})
            assignments, selection = DispatchTargeting.assign_plan(
                DispatchPlan(tasks=[isolated], rationale="原任务已对账并回收执行权后重新评分"),
                candidates,
            )
            if not assignments:
                continue  # Capacity/authority may change; keep the original blocked task.
            chosen = assignments[0]["dispatch_contract"]
            replacement = {
                **copy.deepcopy(contract),
                **{key: chosen[key] for key in _IDENTITY_FIELDS},
            }
            if replacement == contract:
                continue
            if (
                queue.reassign_employee(
                    original.run_id,
                    run_repository=repository,
                    expected_execution_count=execution.execution_count,
                    expected_contract_digest=canonical_hash(contract),
                    replacement_contract=replacement,
                    selection=selection,
                )
                is not None
            ):
                recovered += 1
        except EmployeeDispatchError as exc:
            # Explicit blocked reasons are retained with the original generation;
            # they do not clear effects, approvals or a private SDK employee gate.
            with queue.transaction() as db:
                row = db.get(AgentTaskExecutionRecord, original.run_id)
                if (
                    row is None
                    or row.state != "blocked"
                    or row.execution_count != execution.execution_count
                    or row.lease_owner
                ):
                    continue
                if (
                    db.query(AgentTaskExecutionRecord)
                    .filter_by(
                        run_id=original.run_id,
                        state="blocked",
                        execution_count=execution.execution_count,
                        lease_owner=row.lease_owner,
                    )
                    .update(
                        {AgentTaskExecutionRecord.last_error_code: exc.code},
                        synchronize_session=False,
                    )
                    != 1
                ):
                    continue
                changed = copy.deepcopy(original)
                changed.error = exc.code
                changed.add_event(
                    "dispatch.reassignment_blocked",
                    str(exc),
                    {"error_code": exc.code, "execution_count": execution.execution_count},
                )
                if not repository.save_if_unchanged_in_session(db, changed, original):
                    db.rollback()
        except RECOVERABLE_ERRORS:
            continue  # Original evidence stays blocked until a later recovery pass.
    return recovered
