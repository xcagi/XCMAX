"""Adapt the existing SQL task queue to the fixed runtime's durable request ledger."""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.application.agent_orchestrator.run_models import (
    AgentRun,
    RunContextScope,
    utc_now_iso,
)
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_models import AgentTaskExecution
from app.application.agent_orchestrator.task_execution_repository import (
    get_task_execution_repository,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.worker_repository import lock_execution_claim
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    base_runtime_result,
    model_unsettled,
    withhold_runtime_output,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def durable_queue(repository: SQLAlchemyAgentRunRepository) -> SQLAlchemyTaskExecutionRepository:
    queue = get_task_execution_repository()
    if not isinstance(queue, SQLAlchemyTaskExecutionRepository):
        raise XiaoxBindingError("durable_storage_required", "后台运行需要持久化任务队列")
    with repository.transaction(read_only=True) as db, queue.transaction(read_only=True) as queued:
        if db.get_bind() is not queued.get_bind():
            raise XiaoxBindingError("durable_storage_required", "任务和队列必须使用同一数据库")
    return queue


def stage_queued_request(
    run: AgentRun, request_key: str, payload: dict[str, Any]
) -> dict[str, Any]:
    XiaoxBindingStore._reject_legacy_binding(run)
    result = {
        **base_runtime_result(run.run_id),
        "execution_state": "queued",
        "exit_status": "queued",
        "resume_required": True,
        "output": "任务已受理，正在等待后台执行。",
    }
    run.status = "queued"
    run.error = ""
    run.metadata["_xiaox_queued_request"] = {
        **copy.deepcopy(payload),
        "request_key": request_key,
        "worker_turn_id": "queue_" + canonical_digest([run.run_id, request_key]),
        "generation": run.metadata["xiaox_runtime"].get("generation", 0),
        "state": "queued",
    }
    run.metadata["runtime_requests"][request_key].update(
        state="queued", result=copy.deepcopy(result)
    )
    run.final_output["xiaox_result"] = copy.deepcopy(result)
    run.add_event("runtime.queued", "原任务已进入后台执行队列")
    return result


def interrupted_queue_result(run: AgentRun, request_key: str) -> dict[str, Any] | None:
    """Use the committed result only for the interrupted worker that owned this queue turn."""
    pending = run.metadata.get("_xiaox_queued_request") or {}
    binding = run.metadata.get("xiaox_runtime") or {}
    requests = run.metadata.get("runtime_requests") or {}
    generation = pending.get("generation")
    worker_turn = pending.get("worker_turn_id")
    if (
        run.status != "blocked"
        or pending.get("request_key") != request_key
        or pending.get("state") != "queued"
        or (requests.get(request_key) or {}).get("state") != "queued"
        or type(generation) is not int
        or binding.get("generation") != generation + 1
        or binding.get("coordinator_active") is not False
        or binding.get("revoked") is not True
        or not isinstance(worker_turn, str)
        or not worker_turn
    ):
        return None
    worker_key = canonical_digest({"turn_id": worker_turn, "owner": run.user_id})
    worker = requests.get(worker_key) or {}
    result = run.final_output.get("xiaox_result")
    if (
        worker.get("state") == "interrupted"
        and worker.get("turn_id") == worker_turn
        and isinstance(result, dict)
        and result.get("run_id") == run.run_id
        and result.get("execution_state") == "unknown"
        and result.get("reconciliation_required") is True
        and result.get("ok") is False
    ):
        return copy.deepcopy(result)
    return None


def _return_queue_result(run: AgentRun, key: str, result: dict[str, Any]) -> None:
    run.metadata["_xiaox_queued_request"]["state"] = "returned"
    run.metadata["runtime_requests"][key].update(
        state="returned", result=copy.deepcopy(result), returned_at=utc_now_iso()
    )


def recover_abandoned_goal_verification(
    store: XiaoxBindingStore,
    run_id: str,
    *,
    claimed: bool = False,
    now: float | None = None,
) -> bool:
    """Retire a lost review owner; the existing lease and queue own its continuation."""
    from app.application.agent_runtime.goal_verification_task import (
        _current_rows,
        _identity,
        compensable_verification,
        interrupted_chat_reply,
        interrupted_verification,
        verify_artifact_bytes,
    )
    from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers, goal_report_coverage
    from app.domain.task_lifecycle.agent_runtime_results import (
        classification_metadata,
        classify_runtime_result,
        released_runtime_artifacts,
    )
    from app.infrastructure.xiaox.receipts import project_child_calls, resume_error

    observed = store.get(run_id)
    metadata = observed.metadata
    job = observed.run.metadata.get(JOB_KEY) or {}
    current_time = time.time() if now is None else now
    if (
        observed.run.status not in {"planning", "running", "retrying"}
        or job.get("state") not in {"running", "pending", "needs_work", "verified", "blocked"}
        or job.get("generation") != metadata.get("generation")
        or not metadata.get("coordinator_active")
        or (not claimed and float(metadata.get("expires_at") or 0) > current_time)
    ):
        return False
    pending = observed.run.metadata.get("_xiaox_queued_request") or {}
    requests = observed.run.metadata.get("runtime_requests") or {}
    admitted = [
        key
        for key, request in requests.items()
        if request.get("state") == "admitted"
        and isinstance(request.get("turn_id"), str)
        and key == canonical_digest({"turn_id": request["turn_id"], "owner": observed.run.user_id})
    ]
    if len(admitted) != 1:
        return False
    worker_key = admitted[0]
    if claimed and (
        pending.get("state") != "queued"
        or pending.get("generation", -1) + 1 != metadata.get("generation")
        or worker_key
        != canonical_digest(
            {
                "turn_id": pending.get("worker_turn_id"),
                "owner": observed.run.user_id,
            }
        )
        or (requests.get(pending.get("request_key")) or {}).get("state") != "queued"
    ):
        return False
    if not claimed and pending.get("state") == "queued":
        return False
    store._validate_authority(observed.run, metadata)
    store._validate_control(observed.run)
    rows = store.receipt_snapshot(run_id)
    binding = store.get(run_id)
    if job.get("job_id") != _identity(binding.run, rows, job.get("output", ""))[
        "job_id"
    ] or resume_error(store, binding, rows):
        return False
    verify_artifact_bytes(rows)
    # Only already observed active time survives a crash. A fresh receipt read
    # above must not charge offline time or reduce the original accumulated use.
    last_observed = max(
        datetime.fromisoformat(observed.run.updated_at).timestamp(),
        float(job.get("observed_at") or job.get("started_at") or 0),
    )

    def recover(run: AgentRun, current: dict[str, Any]) -> AgentRun | None:
        checkpoint = run.metadata.get(JOB_KEY) or {}
        if (
            current.get("generation") != metadata.get("generation")
            or checkpoint.get("job_id") != job.get("job_id")
            or checkpoint.get("state") != job.get("state")
            or run.metadata.get("_xiaox_queued_request", {}) != pending
            or (run.metadata.get("runtime_requests", {}).get(worker_key) or {}).get("state")
            != "admitted"
            or model_unsettled(current)
            or checkpoint.get("job_id")
            != _identity(run, _current_rows(current), checkpoint.get("output", ""))["job_id"]
        ):
            raise XiaoxBindingError("goal_verification_changed", "原核验检查点或请求已变化")
        store._validate_authority(run, current)
        store._validate_control(run)
        current_rows = _current_rows(current)
        if checkpoint["state"] != "running":
            report = run.metadata.get("runtime_goal_verification") or {}
            if (
                report.get("verifier_version") != VERIFIER_VERSION
                or report.get("report_digest") != checkpoint.get("report_digest")
                or report.get("report_digest")
                != canonical_digest(
                    {key: value for key, value in report.items() if key != "report_digest"}
                )
                or any(
                    report.get(key) != checkpoint.get(key)
                    for key in (
                        "goal_digest",
                        "evidence_digest",
                        "response_digest",
                    )
                )
                or (
                    checkpoint["state"] == "verified"
                    and not goal_report_coverage(
                        run.metadata["runtime_goal_contract"],
                        current_rows,
                        checkpoint["output"],
                        goal_answers(run),
                        report,
                    )["completed"]
                )
            ):
                raise XiaoxBindingError("goal_verification_changed", "原核验结论或证据已变化")
        accumulated = float(current.get("active_seconds") or 0)
        started = float(current.get("active_started_at") or last_observed)
        stopped = min(last_observed, float(current.get("deadline_at") or last_observed))
        if (
            not all(math.isfinite(value) for value in (accumulated, started, stopped))
            or accumulated < 0
        ):
            raise XiaoxBindingError("runtime_budget_exhausted", "原任务活跃预算记录无效")
        from app.application.agent_orchestrator.budget import fold_runtime_time, record_runtime_time

        fold_runtime_time(store.repository, run, current)
        record_runtime_time(current, started, max(started, stopped))
        current.pop("active_started_at", None)
        interrupted_verification(run, current, cancelled=False)
        checkpoint["next_attempt_at"] = 0
        limit = float((current.get("runtime_config") or {}).get("max_active_seconds") or 0)
        if (
            checkpoint["state"] != "verified"
            and not current.get("task_time_unbounded")
            and (not math.isfinite(limit) or limit <= 0 or current["active_seconds"] >= limit)
        ):
            checkpoint.update(state="blocked", terminal_code="runtime_budget_exhausted")
        compensating = checkpoint.get("state") == "needs_work"
        if compensating and not compensable_verification(run, current_rows):
            raise XiaoxBindingError("goal_verification_changed", "原核验缺口或剩余预算已变化")
        retryable = checkpoint.get("state") in {"pending", "needs_work"}
        current.update(
            revoked=True,
            coordinator_active=False,
            token_hashes={},
            close_reason="goal_verification_interrupted",
        )
        result = {
            **base_runtime_result(run.run_id),
            "execution_state": "blocked",
            "exit_status": "goal_verification_required",
            "verification_state": checkpoint["state"],
            "retryable": retryable,
            "resume_required": retryable,
            "error_code": "goal_verification_interrupted",
            "output": (
                "原业务回执已保留，独立核验将在原任务继续。"
                if retryable
                else "原业务回执已保留，独立核验的原任务预算已耗尽。"
            ),
            **(
                {"terminal_code": checkpoint["terminal_code"]}
                if checkpoint.get("terminal_code")
                else {}
            ),
        }
        if reply := interrupted_chat_reply(run, current, current_rows):
            result["pending_verification_reply"] = reply
        run.status = "blocked"
        run.error = ""
        if checkpoint["state"] == "verified":
            result = {
                **base_runtime_result(run.run_id),
                "output": checkpoint["output"],
                "goal_response": checkpoint["output"],
                "thread_id": current.get("thread_id", ""),
                "verification_state": "verified",
                "active_seconds": current["active_seconds"],
                "model_request_attempts": len(current.get("model_requests") or {}),
            }
            run.status = classify_runtime_result(
                result,
                current_rows,
                classification_metadata(run),
                str(run.metadata.get("runtime_completion_mode") or "auto"),
                "completed",
            )
            if not result["ok"] or run.status != "completed":
                raise XiaoxBindingError("goal_verification_changed", "原已核验结果尚不满足交付条件")
            project_child_calls(run, current_rows)
            files = released_runtime_artifacts(result)
            result["artifacts"] = [artifact.to_dict() for artifact in run.artifacts] + files
            if files:
                result["output_artifacts"] = files
            result["session_messages"] = [{"role": "assistant", "content": result["output"]}]
            current["runtime_status"] = "completed"
            current["close_reason"] = "completed"
        run.final_output["xiaox_result"] = copy.deepcopy(result)
        run.metadata["runtime_requests"][worker_key].update(
            state="returned",
            result=copy.deepcopy(result),
            returned_at=utc_now_iso(),
        )
        if claimed:
            _return_queue_result(run, pending["request_key"], result)
        run.add_event(
            "runtime.goal.verification.recovered",
            "原核验执行者已退出，仅恢复核验",
            {
                "job_id": checkpoint["job_id"],
                "generation": current["generation"],
            },
        )
        parked = copy.deepcopy(run) if claimed and retryable else None
        if claimed and retryable:
            key = f"{'compensate_' if compensating else ''}{checkpoint['job_id']}_{checkpoint['attempts']}"
            if key in run.metadata["runtime_requests"]:
                raise XiaoxBindingError("binding_conflict", "原核验恢复请求已存在")
            run.metadata["runtime_requests"][key] = {
                "digest": checkpoint["job_id"],
                "state": "admitted",
                "created_at": utc_now_iso(),
                "source": "independent_goal_compensation"
                if compensating
                else "independent_goal_verification",
            }
            stage_queued_request(
                run,
                key,
                {
                    "task": run.message,
                    "input_data": copy.deepcopy(run.metadata.get("_xiaox_input_data")),
                    "history": copy.deepcopy(run.metadata.get("_xiaox_history")),
                    "answer_to_waiting_input": False,
                },
            )
        return parked

    from app.db.models.agent import AgentRunRecord

    previous = binding.run
    current = copy.deepcopy(previous)
    from app.application.agent_orchestrator.budget import fence_time_observations, time_budget_write

    with time_budget_write(run_id), store.repository.transaction() as db:
        parked = recover(current, current.metadata["xiaox_runtime"])
        if not fence_time_observations(db, current):
            raise XiaoxBindingError("goal_verification_changed", "原活动时间证据已变化")
        # The claimed repository fences the original queue lease first. Share
        # the run fence with control admission before checking pause/cancel.
        db.query(AgentRunRecord).filter_by(run_id=run_id).update(
            {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
        )
        store._validate_control(previous)
        expected = previous
        if parked is not None:
            if not store.repository.save_if_unchanged_in_session(db, parked, previous):
                raise XiaoxBindingError("goal_verification_changed", "原核验检查点已变化")
            expected = parked
        if not store.repository.save_if_unchanged_in_session(db, current, expected):
            raise XiaoxBindingError("goal_verification_changed", "原核验检查点已变化")
    return True


def recover_interrupted_queue_request(
    repository: SQLAlchemyAgentRunRepository, run: AgentRun, key: str
) -> dict[str, Any] | None:
    """After owner authorization, publish only this terminal queue receipt in the host DB."""
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.domain.shared_services.conversation_service import (
        ConversationRevisionError,
        lock_conversation_session,
    )

    if not isinstance(repository, SQLAlchemyAgentRunRepository) or not interrupted_queue_result(
        run, key
    ):
        return None
    context = run.metadata.get("runtime_context") or {}
    owner = run.user_id
    session = str(context.get("session_id") or context.get("conversation_id") or "")
    revision = context.get("_conversation_revision")
    if not session or type(revision) is not int or not owner.isdecimal():
        return None
    scope = RunContextScope(
        str(context.get("tenant_id")),
        str(context.get("mod_id") or context.get("active_mod_id") or ""),
        session,
        revision,
    )
    with repository.transaction() as db:
        row = db.get(AgentRunRecord, run.run_id)
        current = repository._record_to_run(row) if row is not None else None
        if current is None or current.user_id != owner or not scope.matches(current):
            return None
        receipt = (current.metadata.get("runtime_requests") or {}).get(key) or {}
        turn = receipt.get("turn_id")
        if not turn or canonical_digest({"turn_id": turn, "owner": owner}) != key:
            return None
        if receipt.get("state") == "returned":
            return copy.deepcopy(receipt.get("result"))
        result = interrupted_queue_result(current, key)
        if (
            result is None
            or current.metadata.get("non_retryable") is not True
            or (current.metadata.get("recovery") or {}).get("state")
            != "manual_reconciliation_required"
        ):
            return None
        try:
            lock_conversation_session(
                db, session_id=session, user_id=int(owner), expected_revision=revision
            )
        except (ConversationRevisionError, PermissionError):
            return None
        execution = AgentTaskExecutionRecord
        # The conditional write fences claim/requeue on SQLite as well as SQL engines with row locks.
        fenced = (
            db.query(execution)
            .filter(
                execution.run_id == current.run_id,
                execution.user_id == owner,
                execution.tenant_id == scope.tenant_id,
                execution.state == "failed",
                execution.finished_at.is_not(None),
                execution.lease_owner.is_(None),
                execution.lease_expires_at.is_(None),
            )
            .update({execution.state: "failed"}, synchronize_session=False)
        )
        if fenced != 1:
            return None
        returned = copy.deepcopy(current)
        _return_queue_result(returned, key, result)
        return result if repository.save_if_unchanged_in_session(db, returned, current) else None


def enqueue_resume(
    store: XiaoxBindingStore,
    parent: AgentRun,
    mutation: Callable[[AgentRun, dict[str, Any]], None],
    *,
    model_receipt: tuple[str, str] | None = None,
    verification_rejection: tuple[str, str] | None = None,
    prepare: Callable[[AgentRun, dict[str, Any]], None] | None = None,
    receipt_continuation: bool = False,
) -> AgentRun:
    """Publish a continuation and its queue row in the same host transaction."""
    from app.application.agent_orchestrator.task_models import task_from_run
    from app.application.agent_runtime.goal_verification_task import settled_context_review
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.domain.task_lifecycle.adapters import (
        canonicalize,
        execution_requeue_allowed,
    )
    from app.domain.task_lifecycle.control import SessionBook, remember
    from app.infrastructure.xiaox.receipt_projection import (
        evidence_analysis_setup_failed,
        interrupted_pause_split,
        model_receipt_recovery,
        stage_continuation_checkpoint,
        validate_synchronous_continuation_receipts,
    )

    store._reject_legacy_binding(parent)
    repository = store.repository
    queue = durable_queue(repository)
    setup_retry = evidence_analysis_setup_failed(parent)
    legacy_pause = prepare is not None and interrupted_pause_split(parent)
    current = copy.deepcopy(parent)
    metadata = current.metadata.setdefault("xiaox_runtime", {})
    if model_receipt is not None and model_receipt_recovery(parent) != model_receipt:
        raise XiaoxBindingError("evidence_mismatch", "原模型回执不满足续跑条件")
    if verification_rejection and (
        model_receipt or settled_context_review(parent) != verification_rejection
    ):
        raise XiaoxBindingError("evidence_mismatch", "原拒绝回执不满足独立核验续跑条件")
    recovery_receipt = model_receipt or verification_rejection
    # Conversation authorization can take a write lock in the same SQLite
    # database. Check it before the queue CAS and again in the claimed worker.
    store._validate_authority(current, metadata)
    with repository.transaction() as db:
        execution = db.get(AgentTaskExecutionRecord, parent.run_id)
        if recovery_receipt and (
            execution is None
            or execution.state != "unknown"
            or execution.last_error_code != "needs_verification"
        ):
            raise XiaoxBindingError("binding_conflict", "原队列不存在待核对的模型请求")
        if execution is not None:
            task = task_from_run(parent)
            if (execution.user_id, str(execution.tenant_id or ""), execution.task_id) != (
                parent.user_id,
                task.tenant_id,
                task.task_id,
            ):
                raise XiaoxBindingError("owner_changed", "原执行队列不属于当前任务")
            book = SessionBook(db)
            tenant = str(execution.tenant_id or "")
            control = book.get("agent", tenant, parent.run_id)
            if (
                execution.lease_owner
                or execution.lease_expires_at
                or (execution.last_error_code == "needs_verification" and not recovery_receipt)
                or control.get("effects")
            ):
                raise XiaoxBindingError("reconciliation_required", "原执行权或业务效果尚未核对")
            if not recovery_receipt and not execution_requeue_allowed(
                str(execution.state), retryable=True
            ):
                raise XiaoxBindingError("binding_conflict", "原任务仍有执行权或已经结束")
            matched = (
                db.query(AgentTaskExecutionRecord)
                .filter(
                    AgentTaskExecutionRecord.run_id == parent.run_id,
                    AgentTaskExecutionRecord.state == execution.state,
                    AgentTaskExecutionRecord.execution_count == execution.execution_count,
                    AgentTaskExecutionRecord.lease_owner.is_(None),
                    AgentTaskExecutionRecord.lease_expires_at.is_(None),
                )
                .update(
                    {AgentTaskExecutionRecord.updated_at: execution.updated_at},
                    synchronize_session=False,
                )
            )
            if matched != 1:
                raise XiaoxBindingError("binding_conflict", "任务执行权已变化")
        if recovery_receipt:
            current.status = "running"
            current.metadata.pop("non_retryable", None)
            current.metadata.pop("recovery", None)
            current.add_event(
                "runtime.model.resume_queued",
                "原模型拒绝回执已核对，仅继续独立核验"
                if verification_rejection
                else "原模型回执已核对，继续原任务",
                {"model_request_id": recovery_receipt[1], "request_key": recovery_receipt[0]},
            )
            remember(
                control,
                at=utc_now_iso(),
                source="unknown",
                target="blocked",
                code="xiaox_model_receipt_recovered",
                actor="",
            )
            book.put("agent", tenant, current.run_id, control)
            execution.state = "blocked"
        elif prepare is not None:
            prepare(current, metadata)
        elif setup_retry:
            current.status = "running"
            current.error = ""
        elif current.status == "blocked":
            if (current.final_output.get("xiaox_result") or {}).get("retryable") is not True:
                raise XiaoxBindingError("run_inactive", "原任务尚不满足安全续跑条件")
            # Explicit new request admission and the durable queue claim share
            # this CAS. Preserve all original goals, receipts and budget use;
            # existing pause/cancel, parent controls and unknown-effect guards
            # still apply below before the transaction can commit.
            current.status = "running"
            current.error = ""
            current.add_event("run.resumed", "按用户新请求继续原 Xiaox 任务")
        store._validate_control(current)
        pending = current.metadata.get("_xiaox_queued_request") or {}
        if metadata.get("coordinator_active"):
            raise XiaoxBindingError("binding_conflict", "原任务已有待执行或活动的运行请求")
        paused_worker = False
        if pending.get("state") == "queued":
            worker_key = canonical_digest(
                {"turn_id": pending.get("worker_turn_id"), "owner": current.user_id}
            )
            requests = current.metadata.get("runtime_requests") or {}
            retired_worker = requests.get(worker_key)
            paused_worker = (
                execution is not None
                and execution.state == "paused"
                and metadata.get("revoked") is True
                and type(pending.get("generation")) is int
                and metadata.get("generation", 0) == pending["generation"] + 1
                and isinstance(retired_worker, dict)
                and retired_worker.get("state") == "admitted"
            )
            if metadata.get("close_reason") != "paused" or (
                not paused_worker
                and (
                    metadata.get("generation", 0) != pending.get("generation")
                    or retired_worker is not None
                )
            ):
                raise XiaoxBindingError("binding_conflict", "原排队请求尚未安全结束")
            # Retire the unclaimed request or the paused worker's revoked turn.
            # Model and tool receipts stay in the parent and are checked below.
            returned = {
                "state": "returned",
                "returned_at": utc_now_iso(),
                "result": {
                    **base_runtime_result(current.run_id),
                    "execution_state": "paused",
                    "exit_status": "paused",
                    "resume_required": True,
                },
            }
            requests[pending["request_key"]].update(returned)
            if paused_worker:
                requests[worker_key].update(copy.deepcopy(returned))
        if legacy_pause and not paused_worker:
            raise XiaoxBindingError("binding_conflict", "旧暂停任务没有匹配的已撤销执行权")
        if model_unsettled(metadata) or any(
            call.get("state") in {"claimed", "unknown"}
            for call in metadata.get("calls", {}).values()
        ):
            raise XiaoxBindingError("reconciliation_required", "原任务结果尚未确定，不能重放")
        expected, first_admission = parent, False
        if canonicalize("agent", parent.status) == "running":
            first_admission = stage_continuation_checkpoint(db, queue, current, execution)
        if first_admission or receipt_continuation:
            # Parent queue -> child queue/run -> parent run. Existing and first
            # queues must both settle exact original effects before admitting
            # another decision turn; a final parent CAS rolls all changes back.
            validate_synchronous_continuation_receipts(db, parent, first_admission=first_admission)
        if canonicalize("agent", parent.status) == "running":
            if not repository.save_if_unchanged_in_session(db, current, parent):
                raise XiaoxBindingError("binding_conflict", "原任务状态已变化，请重新读取")
            expected = copy.deepcopy(current)
            # Commands share this run fence. Recheck after acquiring it, while
            # the original parent still supplies its resumable control state.
            store._validate_control(parent)
        mutation(current, metadata)
        if not repository.save_if_unchanged_in_session(
            db,
            current,
            expected,
            allow_verified_xiaox_recovery=bool(recovery_receipt) or setup_retry or legacy_pause,
        ):
            raise XiaoxBindingError("binding_conflict", "原任务状态已变化，请重新读取")
        if not first_admission:
            queue.enqueue_in_session(db, current, requested_by=current.user_id, retryable=True)
    return current


class _ClaimedRuntimeRepository(SQLAlchemyAgentRunRepository):
    """Fence every runtime write, including CAS, with the existing queue lease."""

    def __init__(
        self, repository: SQLAlchemyAgentRunRepository, execution: AgentTaskExecution, owner: str
    ):
        super().__init__(
            session_factory=repository._session_factory,
            auto_create=repository.allows_schema_setup,
        )
        self._execution = copy.deepcopy(execution)
        self._owner = owner

    @contextmanager
    def _session_scope(self, *, read_only: bool = False) -> Iterator[Session]:
        with super()._session_scope(read_only=read_only) as db:
            if not read_only:
                lock_execution_claim(
                    db,
                    run_id=self._execution.run_id,
                    owner_id=self._owner,
                    execution_count=self._execution.execution_count,
                )
            yield db


def _recover_before_first_dispatch(
    store: XiaoxBindingStore, run: AgentRun, worker_key: str
) -> bool:
    """Re-arm the same request only from a fenced, durable pre-dispatch checkpoint."""
    from app.application.agent_runtime.verification_budget import JOB_KEY

    def rearm(parent: AgentRun, binding: dict[str, Any]) -> None:
        pending = parent.metadata.get("_xiaox_queued_request") or {}
        requests = parent.metadata.get("runtime_requests") or {}
        previous = requests.get(worker_key) or {}
        if (
            parent.status != "queued"
            or pending.get("state") != "queued"
            or pending.get("generation") != 0
            or binding.get("generation") != 1
            or binding.get("dispatch_phase") != "preparing"
            or binding.get("thread_id")
            or binding.get("model_requests")
            or binding.get("model_reconciliation_required")
            or binding.get("calls")
            or parent.tool_calls
            or parent.metadata.get(JOB_KEY)
            or previous.get("state") != "admitted"
            or not isinstance(previous.get("digest"), str)
            or previous.get("turn_id") != pending.get("worker_turn_id")
            or (requests.get(pending.get("request_key")) or {}).get("state") != "queued"
        ):
            raise XiaoxBindingError("reconciliation_required", "缺少原请求未开始执行的检查点")
        store._validate_authority(parent, binding)
        store._validate_control(parent)
        started = float(binding.get("active_started_at") or 0)
        spent = float(binding.get("active_seconds") or 0) + max(0.0, time.time() - started)
        limit = float((binding.get("runtime_config") or {}).get("max_active_seconds") or 0)
        if (
            not math.isfinite(started)
            or started <= 0
            or not math.isfinite(spent)
            or not math.isfinite(limit)
            or (not binding.get("task_time_unbounded") and spent >= limit)
        ):
            raise XiaoxBindingError("runtime_budget_exhausted", "原任务运行时限已耗尽")
        binding.update(
            active_seconds=spent,
            coordinator_active=False,
            revoked=True,
            token_hashes={},
            dispatch_phase="rearmed",
        )
        binding.pop("active_started_at", None)
        pending["generation"] = binding["generation"]
        parent.add_event(
            "runtime.queue.recovered_before_dispatch",
            "原执行者在模型和工具调用前退出，已恢复同一个请求",
            {"worker_turn_id": previous["turn_id"], "request_digest": previous["digest"]},
        )
        del requests[worker_key]

    if (run.metadata.get("xiaox_runtime") or {}).get("dispatch_phase") != "preparing":
        return False
    try:
        store.update(run.run_id, rearm)
    except XiaoxBindingError:
        return False
    return True


def _execute_queued_runtime(
    repository: SQLAlchemyAgentRunRepository, execution: AgentTaskExecution, owner: str
) -> dict[str, Any]:
    """Consume one saved HTTP request; lease recovery cannot invent another turn."""
    from app.application.agent_runtime.gateway import _failure, run_runtime_task

    claimed = _ClaimedRuntimeRepository(repository, execution, owner)
    store = XiaoxBindingStore(claimed)
    if execution.recovery_count:
        recover_abandoned_goal_verification(store, execution.run_id, claimed=True)
    binding = store.get(execution.run_id)
    run, metadata = binding.run, binding.metadata
    pending = run.metadata.get("_xiaox_queued_request")
    if not isinstance(pending, dict):
        raise XiaoxBindingError("request_missing", "原任务缺少已保存的队列请求")
    original = (run.metadata.get("runtime_requests") or {}).get(pending["request_key"], {})
    if pending.get("state") == "returned" and isinstance(original.get("result"), dict):
        return copy.deepcopy(original["result"])
    worker_key = canonical_digest({"turn_id": pending["worker_turn_id"], "owner": run.user_id})
    previous = (run.metadata.get("runtime_requests") or {}).get(worker_key)
    if (
        previous is not None
        and execution.recovery_count
        and _recover_before_first_dispatch(store, run, worker_key)
    ):
        binding = store.get(run.run_id)
        run, metadata = binding.run, binding.metadata
        pending = run.metadata["_xiaox_queued_request"]
        previous = None
    result: dict[str, Any]
    if previous is not None:
        stored_result = previous.get("result")
        if not isinstance(stored_result, dict):
            stored_result = interrupted_queue_result(run, pending["request_key"])
        if isinstance(stored_result, dict):
            result = copy.deepcopy(stored_result)
        else:
            result = _failure(
                "reconciliation_required", "后台请求结果尚未确定，未重放", run_id=run.run_id
            )
            result.update(execution_state="unknown", reconciliation_required=True)
    else:
        store._validate_authority(run, metadata)
        store._validate_control(run)
        if metadata.get("generation", 0) != pending["generation"] or model_unsettled(metadata):
            raise XiaoxBindingError("reconciliation_required", "原运行状态已变化，不能重放队列请求")
        context = binding.context
        context["turn_id"] = pending["worker_turn_id"]
        actions = run.metadata.get("runtime_allowed_actions")
        gate = None
        if run.metadata.get("runtime_gate_required"):
            from app.application.employee_runtime.agent import restore_xiaox_employee_gate

            restored, gate = restore_xiaox_employee_gate(
                str(context.get("employee_id") or ""),
                context,
                input_data=copy.deepcopy(run.metadata.get("_xiaox_input_data")),
            )
            if sorted(restored) != sorted(actions or []):
                raise XiaoxBindingError("owner_changed", "原员工能力范围已变化")
        try:
            result = run_runtime_task(
                run_id=run.run_id,
                task=pending["task"],
                system_prompt=run.metadata["_xiaox_system_prompt"],
                runtime_context=context,
                history=copy.deepcopy(pending.get("history")),
                input_data=copy.deepcopy(pending.get("input_data")),
                completion_mode=run.metadata["runtime_completion_mode"],
                allowed_actions=actions,
                gate=gate,
                answer_to_waiting_input=pending.get("answer_to_waiting_input", False),
                _repository=claimed,
            )
        except asyncio.CancelledError:
            interrupted = interrupted_queue_result(
                store.get(run.run_id).run, pending["request_key"]
            )
            if interrupted is None:
                raise
            result = interrupted

    def finish(parent: AgentRun, current: dict[str, Any]) -> None:
        request = parent.metadata.get("_xiaox_queued_request") or {}
        if request.get("request_key") != pending["request_key"]:
            raise XiaoxBindingError("binding_conflict", "队列请求已变化")
        if model_unsettled(current) or any(
            call.get("state") in {"claimed", "unknown"}
            for call in current.get("calls", {}).values()
        ):
            if result.get("ok") is True:
                withhold_runtime_output(
                    result, status="unknown", error="执行或模型计量结果尚未确定，请核对原任务回执"
                )
            result.update(
                ok=False,
                business_completed=False,
                verified_operations=False,
                execution_state="unknown",
                exit_status="unknown",
                reconciliation_required=True,
            )
        _return_queue_result(parent, pending["request_key"], result)
        if result.get("reconciliation_required"):
            parent.metadata.update(
                non_retryable=True, recovery={"state": "manual_reconciliation_required"}
            )
            current.update(
                revoked=True, coordinator_active=False, close_reason="reconciliation_required"
            )
        if parent.status in {"queued", "running"}:
            state = result.get("execution_state")
            if state in {"completed", "waiting_user", "running", "paused", "cancelled"}:
                parent.status = state
            elif state in {"waiting_input", "waiting_auth", "waiting_approval"}:
                parent.status = "waiting_user"
            elif state == "blocked" or result.get("reconciliation_required"):
                parent.status = "blocked"
            else:
                parent.status = "failed"
            parent.final_output["xiaox_result"] = copy.deepcopy(result)

    store.update(run.run_id, finish)
    return result


def execute_queued_runtime(
    repository: SQLAlchemyAgentRunRepository, execution: AgentTaskExecution, owner: str
) -> dict[str, Any]:
    from app.application.agent_runtime.gateway import _failure

    try:
        result = _execute_queued_runtime(repository, execution, owner)
    except XiaoxBindingError as exc:
        code, message = exc.code, str(exc)
        result = _failure(code, message, run_id=execution.run_id)
        if code in {"paused", "cancelled"}:
            result["execution_state"] = code
        else:
            result["execution_state"] = "blocked"
        if code == "reconciliation_required":
            result.update(execution_state="unknown", reconciliation_required=True)

        def blocked(run: AgentRun, metadata: dict[str, Any]) -> None:
            if run.status not in {"paused", "cancelled", "completed", "rejected"}:
                run.status = "blocked"
                run.error = message
                run.final_output["xiaox_result"] = copy.deepcopy(result)
            pending = run.metadata.get("_xiaox_queued_request") or {}
            if pending.get("request_key") in (run.metadata.get("runtime_requests") or {}):
                _return_queue_result(run, pending["request_key"], result)
            if result.get("reconciliation_required"):
                run.metadata.update(
                    non_retryable=True, recovery={"state": "manual_reconciliation_required"}
                )
            metadata.update(revoked=True, coordinator_active=False, close_reason=code)

        XiaoxBindingStore(_ClaimedRuntimeRepository(repository, execution, owner)).update(
            execution.run_id, blocked
        )
    # A semantic timeout is not an unknown business effect. Close only exact
    # delegated effects proven by their current independent SQL receipts before
    # the queue decides whether this worker's result requires reconciliation.
    from app.application.agent_orchestrator.resume_transaction import unresolved_effects
    from app.db.models.agent import AgentRunRecord

    claimed = _ClaimedRuntimeRepository(repository, execution, owner)
    with claimed.transaction() as db:
        record = db.get(AgentRunRecord, execution.run_id)
        current = claimed._record_to_run(record) if record is not None else None
        if current is not None:
            unresolved_effects(db, current, clear_confirmed=True)
    # The claim-fenced run receipt has committed before touching the originating
    # conversation database. A detached chat view does not own that write.
    try:
        run = repository.get(execution.run_id)
    except RECOVERABLE_ERRORS:
        logger.warning("queued runtime receipt could not be read for chat history", exc_info=True)
        return result
    if run is not None:
        context = run.metadata.get("runtime_context") or {}
        pending = run.metadata.get("_xiaox_queued_request") or {}
        original = (run.metadata.get("runtime_requests") or {}).get(pending.get("request_key"), {})
        if context.get("session_id") or context.get("conversation_id"):
            from app.application.ai_chat.conversation_history import reconcile_queued_chat_reply

            reconcile_queued_chat_reply(
                context, str(original.get("turn_id") or ""), run.run_id, run=run
            )
    return result
