"""Daily triggers admit occurrences to the existing SQL task and execution queue.

An AgentTask identifies a tenant/owner/job/employee series. Its active AgentRun
is the frozen scheduled occurrence; the shared dispatcher owns all execution.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.run_audit_scope import child_result_state
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.task_models import task_from_run
from app.application.agent_orchestrator.unified_task import (
    UnifiedTaskConflictError,
    _assert_reused_run_scope,
)
from app.application.agent_orchestrator.worker_repository import assert_shared_task_storage
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.domain.task_lifecycle.results import execution_result_outcome_unknown
from app.infrastructure.auth.agent_mod_scope import validate_actor_context

if TYPE_CHECKING:
    from app.application.employee_runtime.scheduler import EmployeeCronJob

SOURCE = "employee_cron"


def task_id(job: EmployeeCronJob, context: dict[str, Any]) -> str:
    return (
        "employee_cron_"
        + canonical_hash(
            [
                str(context.get("tenant_id")),
                str(context.get("user_id")),
                job.job_id,
                job.employee_id,
            ]
        )[:40]
    )


def cron_task_correlation(run: AgentRun, context: dict[str, Any], plan: Any) -> bool:
    """Recognize the original host cron identity, never a caller's source flag."""
    occurrence = run.metadata.get("cron_occurrence")
    original = run.metadata.get("runtime_context") or {}
    task = run.metadata.get("task_context") or {}
    if (
        not isinstance(occurrence, dict)
        or set(occurrence) != {"job_id", "employee_id", "scheduled_for"}
        or not all(isinstance(value, str) and value for value in occurrence.values())
        or plan is None
        or plan.metadata.get("source") != SOURCE
        or len(plan.nodes) != 1
        or len(run.steps) != 1
    ):
        return False
    try:
        if datetime.fromisoformat(occurrence["scheduled_for"]).tzinfo is None:
            return False
    except ValueError:
        return False
    # Same frozen series/occurrence derivation as scheduler_canonical._candidate.
    identity = (
        "employee_cron_"
        + canonical_hash(
            [
                str(original.get("tenant_id")),
                run.user_id,
                occurrence["job_id"],
                occurrence["employee_id"],
            ]
        )[:40]
    )
    key = canonical_hash([identity, occurrence["scheduled_for"]])
    node, step = plan.nodes[0], run.steps[0]
    return bool(
        original.get("source") == SOURCE
        and str(original.get("user_id")) == run.user_id
        and original.get("task_id") == task.get("task_id") == identity
        and plan.plan_id == run.plan_id == f"employee-cron-{key}"
        and original.get("turn_id") == original.get("idempotency_key") == key
        and all(
            original.get(field) == context.get(field) == identity
            for field in ("conversation_id", "session_id")
        )
        and (node.node_id, node.tool_id, node.action) == ("employee", "employee", "execute")
        and node.params.get("employee_id") == occurrence["employee_id"]
        and (step.node_id, step.tool_id, step.action, step.params)
        == (node.node_id, node.tool_id, node.action, node.params)
        and run.metadata.get("task_request_fingerprint") == canonical_hash(node.params)
    )


def _assert_context(context: dict[str, Any]) -> None:
    if validate_actor_context(context) is not None:
        raise UnifiedTaskConflictError("定时任务需要有效的原账号授权，不能使用请求中的身份声明")


def _assert_original(run: AgentRun, job: EmployeeCronJob, context: dict[str, Any]) -> None:
    saved = run.metadata.get("cron_occurrence") or {}
    if (
        saved.get("job_id") != job.job_id
        or saved.get("employee_id") != job.employee_id
        or (run.metadata.get("task_context") or {}).get("task_id") != task_id(job, context)
    ):
        raise UnifiedTaskConflictError("定时任务原执行的身份无法核验")
    _assert_reused_run_scope(
        run,
        user_id=str(context["user_id"]),
        tenant_id=str(context["tenant_id"]),
        runtime_context=context,
    )


def receipt(run: AgentRun, *, replay: bool) -> dict[str, Any]:
    state = child_result_state(run)
    return {
        "success": state == "completed",
        "execution_state": state,
        "run_id": run.run_id,
        "agent_run_id": run.run_id,
        "task_id": (run.metadata.get("task_context") or {}).get("task_id"),
        "scheduled_for": (run.metadata.get("cron_occurrence") or {}).get("scheduled_for"),
        "state_dimensions": run_state_dimensions(run),
        "deduplicated": replay,
        "retryable": False,
        "requires_reconciliation": state == "unknown",
        "final_output": copy.deepcopy(run.final_output),
    }


def read_occurrence(
    job: EmployeeCronJob,
    context: dict[str, Any],
    repository: SQLAlchemyAgentRunRepository,
) -> dict[str, Any] | None:
    """Read the exact series; reads never enqueue, resume, approve or execute."""
    _assert_context(context)
    run = _read_original(job, context, repository)
    if run is None:
        return None
    _assert_original(run, job, context)
    return receipt(run, replay=True)


def _read_original(
    job: EmployeeCronJob,
    context: dict[str, Any],
    repository: SQLAlchemyAgentRunRepository,
) -> AgentRun | None:
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    with repository.transaction(read_only=True) as db:
        row = (
            db.query(AgentTaskRecord, AgentRunRecord)
            .outerjoin(AgentRunRecord, AgentRunRecord.run_id == AgentTaskRecord.active_run_id)
            .filter(
                AgentTaskRecord.tenant_id == str(context["tenant_id"]),
                AgentTaskRecord.user_id == str(context["user_id"]),
                AgentTaskRecord.task_id == task_id(job, context),
            )
            .one_or_none()
        )
        if row is None:
            return None
        if row[1] is None:
            raise UnifiedTaskConflictError("定时任务的原运行不可用，不能重新派发")
        return repository._record_to_run(row[1])


def _candidate(
    job: EmployeeCronJob,
    *,
    task: str,
    payload: dict[str, Any],
    context: dict[str, Any],
    scheduled_for: datetime,
    repository: SQLAlchemyAgentRunRepository,
) -> AgentRun:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import validate_tool_call
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    if scheduled_for.tzinfo is None:
        raise UnifiedTaskConflictError("定时任务必须绑定有时区的计划时间")
    identifier = task_id(job, context)
    occurrence = {
        "job_id": job.job_id,
        "employee_id": job.employee_id,
        "scheduled_for": scheduled_for.astimezone(UTC).isoformat(),
    }
    key = canonical_hash([identifier, occurrence["scheduled_for"]])
    context = {
        **context,
        "source": SOURCE,
        "task_type": "employee",
        "task_id": identifier,
        "task_attempt": 1,
        "conversation_id": identifier,
        "session_id": identifier,
        "turn_id": key,
        "idempotency_key": key,
    }
    inputs = copy.deepcopy(payload)
    for reserved in (
        "session_id",
        "user_id",
        "tenant_id",
        "workspace_root",
        "_runtime_context",
        "runtime_context",
        "_actor_authorization",
        "_mod_authorization",
        "run_id",
        "agent_run_id",
        "task_id",
        "turn_id",
        "idempotency_key",
        "cron_job_id",
        "trigger",
    ):
        inputs.pop(reserved, None)
    params = {"employee_id": job.employee_id, "task": task, "input": inputs}
    validation = validate_tool_call("employee", "execute", params)
    if not validation.ok or validation.spec is None:
        raise UnifiedTaskConflictError(validation.message or "定时员工动作未注册")
    spec = validation.spec
    if denial := actor_tool_denial(spec.tool_id, spec.action, context, params):
        raise UnifiedTaskConflictError(str(denial.get("message") or "定时员工动作未授权"))
    plan = PlanGraph(
        plan_id=f"employee-cron-{key}",
        intent=task,
        nodes=[
            WorkflowNode(
                node_id="employee",
                tool_id=spec.tool_id,
                action=spec.action,
                params=params,
                risk=spec.risk,
                idempotent=spec.idempotent,
            )
        ],
        risk_level=spec.risk,
        metadata={"source": SOURCE},
    )
    run = AgentOrchestrator(repository=repository).start_task_from_plan(
        user_id=str(context["user_id"]),
        message=task,
        plan=plan,
        runtime_context=context,
        persist=False,
    )
    run.metadata["cron_occurrence"] = occurrence
    run.metadata["task_request_fingerprint"] = canonical_hash(params)
    return run


def submit_occurrence(
    job: EmployeeCronJob,
    *,
    task: str,
    payload: dict[str, Any],
    context: dict[str, Any],
    scheduled_for: datetime,
    repository: SQLAlchemyAgentRunRepository,
    queue: SQLAlchemyTaskExecutionRepository,
) -> dict[str, Any]:
    """Atomically fence the preceding occurrence before publishing its successor."""
    from sqlalchemy.exc import OperationalError

    _assert_context(context)
    assert_shared_task_storage(repository, queue)
    candidate = _candidate(
        job,
        task=task,
        payload=payload,
        context=context,
        scheduled_for=scheduled_for,
        repository=repository,
    )
    observed = _read_original(job, context, repository)
    if observed is not None:
        _assert_original(observed, job, context)
        _assert_same_slot_input(observed, candidate)
        if child_result_state(observed) not in AGENT_TERMINAL_STATES:
            return receipt(observed, replay=True)
    try:
        return _publish_occurrence(job, context, candidate, scheduled_for, repository, queue)
    except OperationalError as exc:
        if (getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)) == "55P03":
            raise UnifiedTaskConflictError("原定时任务正在变更，请读取原任务后再处理") from exc
        raise


def _assert_same_slot_input(original: AgentRun, candidate: AgentRun) -> bool:
    previous = datetime.fromisoformat(original.metadata["cron_occurrence"]["scheduled_for"])
    following = datetime.fromisoformat(candidate.metadata["cron_occurrence"]["scheduled_for"])
    same_slot = previous == following
    if same_slot and original.metadata.get("task_request_fingerprint") != candidate.metadata.get(
        "task_request_fingerprint"
    ):
        raise UnifiedTaskConflictError("原定时轮次已绑定不同输入，未再次执行")
    return same_slot


def _publish_occurrence(
    job: EmployeeCronJob,
    context: dict[str, Any],
    candidate: AgentRun,
    scheduled_for: datetime,
    repository: SQLAlchemyAgentRunRepository,
    queue: SQLAlchemyTaskExecutionRepository,
) -> dict[str, Any]:
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord
    from app.domain.task_lifecycle.control import SessionBook

    descriptor = task_from_run(candidate)
    with repository.transaction() as db:
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        query = db.query(AgentTaskRecord).filter_by(
            tenant_id=descriptor.tenant_id,
            user_id=descriptor.user_id,
            task_id=descriptor.task_id,
        )
        observed = query.one_or_none()
        original_id = str(observed.active_run_id or "") if observed is not None else ""
        # Existing approval and worker transactions use different lock orders.
        # On PostgreSQL these bounded admission locks never wait on that graph;
        # contention rolls the whole attempt back, preserving the original run.
        original = execution = None
        if original_id:
            saved = (
                db.query(AgentRunRecord)
                .filter_by(run_id=original_id)
                .with_for_update(nowait=True)
                .one_or_none()
            )
            original = repository._record_to_run(saved) if saved is not None else None
            execution = (
                db.query(AgentTaskExecutionRecord)
                .filter_by(run_id=original_id)
                .with_for_update(nowait=True)
                .one_or_none()
            )
            locked = query.populate_existing().with_for_update(nowait=True).one()
            if str(locked.active_run_id or "") != original_id:
                raise UnifiedTaskConflictError("定时任务已由另一调度者推进，请读取原任务")
        else:
            locked = repository._lock_task_record(db, descriptor)
            saved = db.get(AgentRunRecord, locked.active_run_id)
            original = repository._record_to_run(saved) if saved is not None else None
        if original is not None:
            _assert_original(original, job, context)
            same_slot = _assert_same_slot_input(original, candidate)
            previous = datetime.fromisoformat(original.metadata["cron_occurrence"]["scheduled_for"])
            body = SessionBook(db).get("agent", descriptor.tenant_id, original.run_id)
            queue_stopped = execution is not None and (
                (
                    str(execution.run_id),
                    str(execution.task_id),
                    str(execution.user_id),
                    str(execution.tenant_id),
                )
                == (original.run_id, descriptor.task_id, descriptor.user_id, descriptor.tenant_id)
                and str(execution.state) in AGENT_TERMINAL_STATES
                and not execution.lease_owner
                and not execution.lease_expires_at
                and bool(execution.finished_at)
            )
            if (
                not original_id
                or same_slot
                or previous >= scheduled_for
                or original.status not in AGENT_TERMINAL_STATES
                or child_result_state(original) not in AGENT_TERMINAL_STATES
                or execution_result_outcome_unknown(original.final_output)
                or body.get("effects")
                or not queue_stopped
            ):
                return receipt(original, replay=True)
            candidate.metadata["runtime_context"]["task_attempt"] = int(locked.attempt) + 1
            apply_task_context(candidate, candidate.metadata["runtime_context"])
        elif original_id or str(locked.active_run_id or "") != candidate.run_id:
            raise UnifiedTaskConflictError("原定时执行缺失，不能用新轮次替代")
        repository.save_in_session(db, candidate)
        if candidate.status == "queued":
            queue.enqueue_in_session(db, candidate, requested_by=str(context["user_id"]))
        elif candidate.status == "waiting_user":
            queue.enqueue_waiting_approval_in_session(
                db,
                candidate,
                requested_by=str(context["user_id"]),
                approver=str(context["user_id"]),
            )
    return receipt(candidate, replay=False)


def registered_contexts(
    job: EmployeeCronJob, repository: SQLAlchemyAgentRunRepository
) -> list[dict[str, Any]]:
    """Recover server-admitted owners, never an owner named in a pack manifest."""
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    with repository.transaction(read_only=True) as db:
        records = (
            db.query(AgentRunRecord)
            .join(AgentTaskRecord, AgentTaskRecord.active_run_id == AgentRunRecord.run_id)
            .filter(AgentTaskRecord.source == SOURCE)
        )
        contexts = []
        for record in records.yield_per(100):
            run = repository._record_to_run(record)
            if run is None:
                continue
            occurrence = run.metadata.get("cron_occurrence") or {}
            if (
                occurrence.get("job_id") == job.job_id
                and occurrence.get("employee_id") == job.employee_id
            ):
                contexts.append(copy.deepcopy(run.metadata["runtime_context"]))
        return contexts
