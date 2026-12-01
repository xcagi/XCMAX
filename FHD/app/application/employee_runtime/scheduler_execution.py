"""Execution and outcome handling for employee scheduler jobs."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_pending_state,
    execution_result_proven_not_executed,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.application.employee_runtime.scheduler import EmployeeCronJob
logger = logging.getLogger(__name__)


def _facade() -> Any:
    from app.application.employee_runtime import scheduler

    return scheduler


def _execute_job_task(
    job: EmployeeCronJob,
    *,
    task: str | None,
    input_data: dict[str, Any] | None,
    user_id: int,
    workspace_root: str | None,
    session_id: str | None,
    source: str,
) -> tuple[bool, dict[str, Any], str]:
    """执行单个 job 的任务，返回 (ok, result, error)。"""
    if source != "manual":
        from app.application.tenant_workspace_prefs import workspace_life_identity

        try:
            # A clock trigger is not an autonomy level. The legacy env/manifest
            # jobs have no actor binding; never execute them as user 0 or borrow
            # an identity from input_data. Account-scoped scheduled work retains
            # the executor's existing RBAC/approval contract. Autonomous origins
            # require separate evidence on the canonical original task.
            identity = workspace_life_identity(user_id)
            if identity is None or identity["tenant_id"] is None:
                raise ValueError("scheduled_enterprise_actor_missing")
        except RECOVERABLE_ERRORS as exc:
            error = f"定时任务的原账号无法核验，任务尚未开始：{exc}"
            return (
                False,
                {
                    "success": False,
                    "error_code": "scheduled_actor_unavailable",
                    "error": error,
                    "retryable": False,
                    "execution": {"outcome": "not_executed", "committed": False},
                },
                error,
            )
    try:
        from app.application.employee_runtime.executor import execute_employee_task_local
    except ImportError:
        logger.exception("employee cron runtime unavailable before execution")
        error = "宿主未配置员工运行时，任务尚未执行"
        return (
            False,
            {
                "success": False,
                "error": error,
                "execution": {"outcome": "not_executed", "committed": False},
            },
            error,
        )

    try:
        payload = dict(input_data or {})
        # These are host provenance, not model/user overrides.
        payload["trigger"] = source
        payload["cron_job_id"] = job.job_id
        payload.setdefault("approved_write", False)
        payload.setdefault("allow_write", False)
        result = execute_employee_task_local(
            job.employee_id,
            task or job.task,
            payload,
            user_id=user_id,
            workspace_root=workspace_root,
            session_id=session_id,
        )
        ok = bool(result.get("success")) and not execution_result_pending_state(result)
        error = "" if ok else _facade()._result_error(result)
        if (
            not ok
            and not execution_result_pending_state(result)
            and not execution_result_proven_not_executed(result)
        ):
            # Upstream employees may catch an exception after an effect and
            # return only success=False. Failure alone never authorizes replay.
            result = {
                **result,
                "execution_state": "unknown",
                "reconciliation_required": True,
                "retryable": False,
            }
        if not error:
            error = "employee task failed"
        return (ok, result, error)
    except RECOVERABLE_ERRORS:
        logger.exception("run employee cron job failed")
        error = "员工定时任务执行结果待核对"
        return (
            False,
            {
                "success": False,
                "error": error,
                "execution_state": "unknown",
                "reconciliation_required": True,
                "retryable": False,
            },
            error,
        )


def _apply_job_outcome(
    job: EmployeeCronJob,
    *,
    ok: bool,
    error: str,
    duration_ms: float,
    finished: datetime,
    result: dict[str, Any] | None = None,
) -> None:
    """根据执行结果更新 job 状态（含重试调度与告警）。必须在 _facade()._lock 内调用。"""
    job.running = False
    job.runs_total += 1
    job.last_run_at = finished
    job.last_duration_ms = duration_ms
    pending = execution_result_pending_state(result or {})
    if not ok and not pending and not execution_result_proven_not_executed(result or {}):
        pending = "unknown"
    if pending:
        job.last_status = pending
        job.last_error = "原任务尚未完成或结果待核对，请处理原任务，不可重新派发。"
        job.retry_count = 0
        job.next_retry_at = job.next_run_at = None
        job.pending_execution = {"execution_state": pending}
        for envelope in execution_result_envelopes(result or {}):
            for key in ("run_id", "agent_run_id", "task_id", "execution_id"):
                value = envelope.get(key)
                if isinstance(value, (str, int)) and not isinstance(value, bool) and value:
                    job.pending_execution.setdefault(key, str(value))
    elif ok:
        job.success_count += 1
        job.last_status = "success"
        job.last_error = ""
        job.retry_count = 0
        job.next_retry_at = None
        _facade()._last_error = ""
    else:
        job.failure_count += 1
        job.last_error = error or "employee task failed"
        _facade()._last_error = job.last_error
        if (result or {}).get("error_code") == "scheduled_actor_unavailable" or (
            _facade()._is_non_retryable_configuration_error(job.last_error)
        ):
            job.last_status = "blocked_config"
            job.retry_count = 0
            job.next_retry_at = None
            logger.warning("employee cron job blocked by configuration job_id=%s", job.job_id)
        elif job.max_retries > 0 and job.retry_count < job.max_retries:
            job.retry_count += 1
            job.last_status = "retrying"
            backoff = _facade()._retry_backoff_seconds(job.retry_count)
            job.next_retry_at = finished + timedelta(seconds=backoff)
            logger.info(
                "employee cron job retry scheduled job_id=%s retry=%d/%d backoff=%.0fs",
                job.job_id,
                job.retry_count,
                job.max_retries,
                backoff,
            )
        else:
            job.last_status = "failed"
            job.retry_count = 0
            job.next_retry_at = None
    if pending or job.last_status in {"blocked_config", "failed"}:
        _facade()._invoke_alert_hook(job.job_id, job.last_error, job.to_dict())
    if pending:
        return
    if job.enabled:
        try:
            tz = ZoneInfo(job.timezone or "UTC")
        except ZoneInfoNotFoundError:
            tz = ZoneInfo("UTC")
        job.next_run_at = _facade()._next_daily_run(datetime.now(tz), job.hour, job.minute)


def run_employee_cron_job(
    job_id: str,
    *,
    task: str | None = None,
    input_data: dict[str, Any] | None = None,
    user_id: int = 0,
    workspace_root: str | None = None,
    session_id: str | None = None,
    source: str = "manual",
) -> dict[str, Any]:
    """Run a configured employee cron job immediately.

    仅证明未发生副作用的失败可有限退避重试；未决结果保留原执行并阻止重发。
    """
    jid = str(job_id or "").strip()
    with _facade()._lock:
        _facade()._ensure_jobs_locked()
        job = _facade()._jobs.get(jid)
        if job is None:
            return {"success": False, "error": f"unknown employee cron job: {jid}"}
        if job.pending_execution:
            return {
                "success": False,
                "error_code": "employee_cron_pending_execution",
                "error": job.last_error,
                "job": job.to_dict(),
                "result": dict(job.pending_execution),
            }
        if job.running:
            return {
                "success": False,
                "error": f"employee cron job already running: {jid}",
                "job": job.to_dict(),
            }
        job.running = True
        job.last_status = "running"
        if source == "manual":
            job.retry_count = 0
            job.next_retry_at = None
    started = datetime.now(UTC)
    (ok, result, error) = _facade()._execute_job_task(
        job,
        task=task,
        input_data=input_data,
        user_id=user_id,
        workspace_root=workspace_root,
        session_id=session_id,
        source=source,
    )
    finished = datetime.now(UTC)
    duration_ms = round((finished - started).total_seconds() * 1000, 1)
    with _facade()._lock:
        job = _facade()._jobs[jid]
        _facade()._apply_job_outcome(
            job, ok=ok, error=error, duration_ms=duration_ms, finished=finished, result=result
        )
        job_dict = job.to_dict()
    return {"success": ok, "job": job_dict, "result": result}
