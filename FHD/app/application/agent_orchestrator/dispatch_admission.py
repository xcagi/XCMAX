"""Employee admission on the original run and SQL queue, without another scheduler."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.application.agent_orchestrator.run_models import AgentRun, agent_run_from_dict
from app.application.agent_orchestrator.task_models import tenant_id_of_run
from app.domain.task_lifecycle.adapters import LEASED_STATES


class EmployeeDispatchError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def submit_dispatch_batch(
    *, runtime_context: dict[str, Any], task: str, work_order_id: str, assignments: list[dict]
) -> dict[str, Any]:
    from app.application.agent_orchestrator.dispatch_batch import submit_dispatch_batch as submit

    return submit(
        runtime_context=runtime_context,
        task=task,
        work_order_id=work_order_id,
        assignments=assignments,
    )


def _profile(run: AgentRun, contract: Any) -> dict[str, Any]:
    from app.application.capability_catalog import authorized_employee, authorized_tool_specs

    context = dict(run.metadata.get("runtime_context") or {})
    if (
        not isinstance(contract, dict)
        or type(contract.get("version")) is not int
        or contract["version"] != 1
        or not isinstance(contract.get("employee_id"), str)
        or not contract["employee_id"]
        or context.get("employee_id") != contract["employee_id"]
        or not isinstance(contract.get("employee_digest"), str)
        or not contract["employee_digest"]
    ):
        raise EmployeeDispatchError("employee_dispatch_invalid", "派工合同与原员工身份不一致")
    tools = contract.get("required_tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(token, str) or len(token.split(".")) != 2 for token in tools
    ):
        raise EmployeeDispatchError("employee_dispatch_invalid", "派工工具要求无效")
    # Scope and permissions come from the persisted actor, never the proposed contract.
    profile = authorized_employee(
        context, contract["employee_id"], expected_digest=contract["employee_digest"]
    )
    if profile is None:
        raise EmployeeDispatchError(
            "employee_authority_changed", "原员工已卸载、停用、撤权或能力版本已变化"
        )
    if profile.get("health_status") in {"disabled", "offline"}:
        raise EmployeeDispatchError("employee_unavailable", "原员工当前不可执行")
    requirements = contract.get("requirements") or {}
    if not isinstance(requirements, dict):
        raise EmployeeDispatchError("employee_dispatch_invalid", "派工需求合同无效")
    for field, limit in (("depends_on", 16), ("resource_keys", 32)):
        values = requirements.get(field, [])
        if (
            not isinstance(values, list)
            or len(values) > limit
            or any(
                not isinstance(value, str) or not value.strip() or len(value) > 4000
                for value in values
            )
        ):
            raise EmployeeDispatchError("employee_dispatch_invalid", "依赖或资源合同无效")
    capabilities = {
        str(row.get("key") or "")
        for row in profile.get("capabilities", [])
        if isinstance(row, dict)
    } | {str(profile.get("capability_id") or f"employee.{contract['employee_id']}.execute")}
    for field, available in (
        ("capability_ids", capabilities),
        ("qualifications", profile.get("verified_qualifications") or []),
        ("environment", profile.get("execution_environment") or []),
    ):
        requested = requirements.get(field) or []
        if (
            not isinstance(requested, list)
            or any(not isinstance(value, str) for value in requested)
            or set(requested) - set(available)
        ):
            raise EmployeeDispatchError(
                "employee_qualification_changed", "原员工不再满足能力、资格或环境硬约束"
            )
    if tools:
        declared = profile.get("authorized_tool_ids") or []
        if not set(tools).issubset(declared):
            raise EmployeeDispatchError("employee_capability_changed", "员工不具备合同要求的工具")
        authorized = authorized_tool_specs(context)
        if any(tuple(token.split(".")) not in authorized for token in tools):
            raise EmployeeDispatchError("employee_tool_revoked", "派工要求的工具权限已失效")
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    for step in run.steps:
        if step.status not in {"completed", "cancelled", "rejected"} and actor_tool_denial(
            step.tool_id, step.action, context, step.params
        ):
            raise EmployeeDispatchError("employee_tool_revoked", "原计划的工具权限已失效")
    return profile


def authorized_dispatch_contract(run: AgentRun, raw: Any) -> dict[str, Any]:
    """Validate the proposed contract against current installed authority."""
    contract = copy.deepcopy(raw)
    if not isinstance(contract, dict):
        raise EmployeeDispatchError("employee_dispatch_invalid", "派工合同无效")
    profile = _profile(run, contract)
    versions = contract.get("capability_versions", {})
    if not isinstance(versions, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in versions.items()
    ):
        raise EmployeeDispatchError("employee_dispatch_invalid", "能力版本快照无效")
    identity = str(profile.get("capability_id") or f"employee.{contract['employee_id']}.execute")
    version = str(profile["contract_digest"])
    if identity in versions and versions[identity] not in {
        version,
        str(profile.get("version") or version),
    }:
        raise EmployeeDispatchError("employee_dispatch_invalid", "员工版本快照冲突")
    declared = {
        str(row.get("key") or "")
        for row in profile.get("capabilities", [])
        if isinstance(row, dict)
    }
    if set(versions) - {identity} - declared or any(
        value != str(profile.get("version") or "")
        for key, value in versions.items()
        if key != identity
    ):
        raise EmployeeDispatchError("employee_dispatch_invalid", "专业能力版本快照冲突")
    contract["capability_versions"] = {**versions, identity: version}
    return contract


def validate_dispatch_selection(contract: dict, selection: dict | None) -> None:
    if isinstance(selection, dict) and "host_selection_seal" in selection:
        from app.application.group_chat.dispatch_learning import _valid_selection

        task_id = (contract.get("requirements") or {}).get("task_id")
        if (
            not _valid_selection(selection)
            or (selection.get("assignments") or {}).get(task_id) != contract["employee_id"]
        ):
            raise EmployeeDispatchError(
                "employee_dispatch_selection_changed", "原派工评分签封或最终员工绑定已变化"
            )


def bind_dispatch_contract(
    run: AgentRun, raw: Any, *, selection: dict[str, Any] | None = None
) -> None:
    """Freeze a freshly authorized selection before publishing the original run."""
    if raw is None:
        return
    contract = authorized_dispatch_contract(run, raw)
    validate_dispatch_selection(contract, selection)
    previous = run.metadata.get("dispatch_contract")
    if previous is not None and previous != contract:
        raise EmployeeDispatchError("employee_dispatch_changed", "原派工合同不可被替换")
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.run_knowledge import bind_employee_dispatch

    bind_employee_dispatch(
        run,
        employee_id=contract["employee_id"],
        capability_versions=contract["capability_versions"],
        selection=selection,
        contract_digest=canonical_hash(contract),
    )
    run.metadata["dispatch_contract"] = contract


def check_dispatch_contract(run: AgentRun) -> str:
    """Revalidate at the worker boundary; an accepted claim is not a lasting grant."""
    contract = run.metadata.get("dispatch_contract")
    if contract is None:
        return ""
    try:
        _profile(run, contract)
    except EmployeeDispatchError as exc:
        return exc.code
    return ""


def worker_dispatch_denial() -> dict[str, Any] | None:
    """Repeat live employee admission before each registered tool invocation."""
    from app.application.agent_orchestrator.business_write_guard import read_worker_run

    run = read_worker_run()
    if run is not None and (code := check_dispatch_contract(run)):
        return {
            "success": False,
            "error_code": code,
            "outcome": "not_started",
            "execution_status": "not_started",
            "retryable": False,
            "message": "原员工能力或权限已变化，本次工具操作未执行",
        }
    return None


def employee_capacity_snapshot(
    context: dict[str, Any], profiles: list[dict[str, Any]], *, queue: Any = None
) -> dict[str, dict[str, Any]]:
    """Read current queue occupancy; this projection is not a slot reservation."""
    from app.application.agent_orchestrator.dispatch_resources import (
        dispatch_holds_resources,
        dispatch_resource_owner,
    )
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    _bound_actor(context)
    queue = queue if queue is not None else get_task_execution_repository()
    if not isinstance(queue, SQLAlchemyTaskExecutionRepository):
        return {}
    observed = utc_now_iso()
    counts: dict[str, dict[str, Any]] = {}
    for row in profiles:
        employee = str(row.get("employee_id") or "")
        if employee:
            counts[employee] = {
                "max_concurrency": _capacity(row),
                "active_count": 0,
                "queue_depth": 0,
                "unknown_count": 0,
                "observed_at": observed,
                "source": "agent_task_executions",
            }
    with queue.transaction(read_only=True) as db:
        if not inspect(db.connection()).has_table(AgentRunRecord.__tablename__):
            return {}
        rows = (
            db.query(AgentRunRecord.payload_json, AgentTaskExecutionRecord.state)
            .join(
                AgentTaskExecutionRecord, AgentTaskExecutionRecord.run_id == AgentRunRecord.run_id
            )
            .filter(
                AgentTaskExecutionRecord.tenant_id == str(context.get("tenant_id") or ""),
                AgentTaskExecutionRecord.state.notin_(("succeeded", "completed", "rejected")),
            )
            .limit(1001)
            .all()
        )
        if len(rows) > 1000:
            return {}  # A truncated sample cannot establish spare capacity.
        owners: dict[str, dict[str, set[str]]] = {
            employee: {"active": set(), "queued": set(), "unknown": set()} for employee in counts
        }
        for payload, state in rows:
            run = agent_run_from_dict(json.loads(payload))
            owner = dispatch_resource_owner(db, run)
            employee = str((owner.metadata.get("runtime_context") or {}).get("employee_id") or "")
            if employee not in owners:
                continue
            if state == "queued":
                owners[employee]["queued"].add(owner.run_id)
            elif dispatch_holds_resources(run, state):
                key = "active" if state in LEASED_STATES else "unknown"
                owners[employee][key].add(owner.run_id)
        for employee, held in owners.items():
            counts[employee]["active_count"] = len(held["active"] - held["unknown"])
            counts[employee]["unknown_count"] = len(held["unknown"])
            counts[employee]["queue_depth"] = len(held["queued"] - held["active"] - held["unknown"])
    for row in counts.values():
        row["remaining_concurrency"] = max(
            row["max_concurrency"] - row["active_count"] - row["unknown_count"], 0
        )
        row["estimated_wait_seconds"] = None  # No fabricated latency model.
    return counts


def publish_dispatch_run(run: AgentRun, repository: Any) -> tuple[AgentRun, bool]:
    """Publish a bound primitive plan and its claimable queue row in one commit."""
    from sqlalchemy.exc import IntegrityError

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_models import task_from_run
    from app.db.models.agent import AgentRunRecord

    queue = get_task_execution_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository) or not isinstance(
        queue, SQLAlchemyTaskExecutionRepository
    ):
        raise EmployeeDispatchError("durable_dispatch_required", "自主派工需要原持久化任务队列")
    with repository.transaction(read_only=True) as runs, queue.transaction(read_only=True) as tasks:
        if runs.get_bind() is not tasks.get_bind():
            raise EmployeeDispatchError("durable_dispatch_required", "派工与任务不属于同一数据库")
    try:
        with repository.transaction() as db:
            repository._lock_task_record(db, task_from_run(run))
            if (prior := db.get(AgentRunRecord, run.run_id)) is not None:
                previous = agent_run_from_dict(json.loads(prior.payload_json))
                db.rollback()  # A losing admission must not leave a new Task projection.
                return previous, False
            repository.save_in_session(db, run)
            queue.enqueue_in_session(db, run, requested_by=run.user_id, require_new=True)
    except IntegrityError:
        winner = repository.get(run.run_id)
        if winner is None:
            raise
        return winner, False
    return copy.deepcopy(run), True


def _capacity(profile: dict[str, Any]) -> int:
    limits = profile.get("limits")
    raw = limits.get("max_concurrency", 1) if isinstance(limits, dict) else 1
    if type(raw) is not int or raw < 1:
        raise EmployeeDispatchError("employee_capacity_invalid", "员工并发上限无效")
    # Installed signed manifest limits constrain execution; they never grant permissions.
    return min(raw, 16)


def _scope_lock(db: Session, tenant: str, employee: str) -> bool:
    if db.get_bind().dialect.name != "postgresql":
        return True
    # Nonblocking, transaction-bound locks avoid lock-order cycles while scanning
    # unrelated employees. Occupancy itself remains exclusively in the SQL queue.
    key = int.from_bytes(
        hashlib.sha256(json.dumps(["employee-dispatch", tenant, employee]).encode()).digest()[:8],
        "big",
        signed=True,
    )
    return bool(db.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}).scalar())


def admit_employee_claim(db: Session, candidate: Any, *, now: str) -> bool:
    from app.infrastructure.llm.trace_store import get_runtime_tracer

    with get_runtime_tracer(__name__).start_as_current_span("agent.dispatch.claim") as span:
        span.set_attribute("task.run_id", candidate.run_id)
        span.set_attribute("task.id", candidate.task_id)
        span.set_attribute("dispatch.execution_count", int(candidate.execution_count))
        result = _admit_employee_claim(db, candidate, now=now)
        span.set_attribute("dispatch.admitted", result)
        return result


def _admit_employee_claim(db: Session, candidate: Any, *, now: str) -> bool:
    """Reserve capacity by the existing queue claim in its existing transaction.

    This function is called only after expired effects have been reconciled.
    SQLite's conditional write serializes admissions; PostgreSQL additionally
    serializes a tenant/employee scope across different queue rows.
    """
    from app.application.agent_orchestrator.dispatch_resources import (
        dispatch_holds_resources,
        dispatch_resource_denial,
        dispatch_resource_owner,
    )
    from app.application.agent_orchestrator.task_execution_models import _deadline
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord

    if not inspect(db.connection()).has_table(AgentRunRecord.__tablename__):
        return True  # A standalone queue has no employee contracts.
    record = db.get(AgentRunRecord, candidate.run_id)
    if record is None:
        return True
    run = agent_run_from_dict(json.loads(record.payload_json))
    contract = run.metadata.get("dispatch_contract")
    if contract is None:
        return True
    employee = str((run.metadata.get("runtime_context") or {}).get("employee_id") or "")
    from opentelemetry import trace

    span = trace.get_current_span()
    span.set_attribute("dispatch.employee_id", employee)
    span.set_attribute("dispatch.contract_digest", str(contract.get("employee_digest") or ""))
    span.set_attribute(
        "task.parent_run_id",
        str((run.metadata.get("runtime_context") or {}).get("parent_run_id") or ""),
    )
    if not _scope_lock(db, str(candidate.tenant_id or ""), employee):
        return False
    # Fence the exact observation even on SQLite, where FOR UPDATE is ignored.
    if (
        db.query(AgentTaskExecutionRecord)
        .filter(
            AgentTaskExecutionRecord.run_id == candidate.run_id,
            AgentTaskExecutionRecord.state == candidate.state,
            AgentTaskExecutionRecord.execution_count == candidate.execution_count,
            AgentTaskExecutionRecord.lease_owner == candidate.lease_owner,
            AgentTaskExecutionRecord.lease_expires_at == candidate.lease_expires_at,
        )
        .update(
            {AgentTaskExecutionRecord.updated_at: candidate.updated_at}, synchronize_session=False
        )
        != 1
    ):
        return False
    if (
        db.query(AgentRunRecord)
        .filter(
            AgentRunRecord.run_id == record.run_id,
            AgentRunRecord.payload_json == record.payload_json,
        )
        .update({AgentRunRecord.status: record.status}, synchronize_session=False)
        != 1
    ):
        return False
    try:
        if run.user_id != candidate.user_id or tenant_id_of_run(run) != (candidate.tenant_id or ""):
            raise EmployeeDispatchError("employee_dispatch_invalid", "派工与原队列身份不一致")
        profile = _profile(run, contract)
        capacity = _capacity(profile)
        from app.domain.task_lifecycle.budget import budget_exceeded_payload

        reservation = run.metadata.get("reserved_cost_units", 0)
        if type(reservation) is not int or reservation < 0:
            raise EmployeeDispatchError("employee_budget_invalid", "原预算预留无效")
        if budget_exceeded_payload(run, additional_cost_units=reservation, scope="dispatch"):
            raise EmployeeDispatchError("employee_budget_exceeded", "原任务执行预算不足")
    except EmployeeDispatchError as exc:
        span.set_attribute("dispatch.denial_code", exc.code)
        _block_claim(db, candidate, run, now=now, code=exc.code)
        return False
    denial = dispatch_resource_denial(db, run)
    owner = dispatch_resource_owner(db, run)
    occupied = (
        db.query(AgentRunRecord.payload_json, AgentTaskExecutionRecord.state)
        .join(AgentTaskExecutionRecord, AgentTaskExecutionRecord.run_id == AgentRunRecord.run_id)
        .filter(
            AgentTaskExecutionRecord.tenant_id == str(candidate.tenant_id or ""),
            AgentTaskExecutionRecord.run_id != candidate.run_id,
            # Unknown work can still hold external resources. Lease expiry alone
            # cannot prove capacity was freed; its original receipt must settle.
            AgentTaskExecutionRecord.state.notin_(("queued", "succeeded", "completed", "rejected")),
        )
        .yield_per(100)
    )
    holders: set[str] = set()
    if not denial:
        for payload, state in occupied:
            other = agent_run_from_dict(json.loads(payload))
            if not dispatch_holds_resources(other, state):
                continue
            other_owner = dispatch_resource_owner(db, other)
            if (
                other_owner.run_id != owner.run_id
                and (other_owner.metadata.get("runtime_context") or {}).get("employee_id")
                == employee
            ):
                holders.add(other_owner.run_id)
        if len(holders) >= capacity:
            denial = "employee_capacity_busy"
    if denial:
        span.set_attribute("dispatch.denial_code", denial)
        db.query(AgentTaskExecutionRecord).filter_by(run_id=candidate.run_id).update(
            {
                AgentTaskExecutionRecord.available_at: _deadline(now, 1),
                AgentTaskExecutionRecord.last_error_code: denial,
                AgentTaskExecutionRecord.updated_at: now,
            },
            synchronize_session=False,
        )
        return False
    return True


def _block_claim(db: Session, candidate: Any, run: AgentRun, *, now: str, code: str) -> None:
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import SessionBook, remember

    run.status, run.error = "blocked", code
    run.add_event("dispatch.admission_blocked", "原派工未通过执行准入，未开始执行", {"code": code})
    SQLAlchemyAgentRunRepository(auto_create=False).save_in_session(db, run)
    db.query(AgentTaskExecutionRecord).filter_by(run_id=candidate.run_id).update(
        {
            AgentTaskExecutionRecord.state: "blocked",
            AgentTaskExecutionRecord.lease_owner: None,
            AgentTaskExecutionRecord.lease_expires_at: None,
            AgentTaskExecutionRecord.heartbeat_at: None,
            AgentTaskExecutionRecord.last_error_code: code,
            AgentTaskExecutionRecord.finished_at: None,
            AgentTaskExecutionRecord.updated_at: now,
        },
        synchronize_session=False,
    )
    book = SessionBook(db)
    body = book.get("agent", str(candidate.tenant_id or ""), candidate.run_id)
    remember(body, at=now, source=candidate.state, target="blocked", code=code, actor="")
    book.put("agent", str(candidate.tenant_id or ""), candidate.run_id, body)
