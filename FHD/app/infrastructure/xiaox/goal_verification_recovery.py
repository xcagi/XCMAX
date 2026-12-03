"""Recover the original verification checkpoint under its existing SQL ownership."""

from __future__ import annotations

import copy
import math
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import base_runtime_result, model_unsettled
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore


def recover_abandoned_goal_verification(
    store: XiaoxBindingStore,
    run_id: str,
    *,
    stage_queued_request: Callable[[AgentRun, str, dict[str, Any]], dict[str, Any]],
    return_queue_result: Callable[[AgentRun, str, dict[str, Any]], None],
    claimed: bool = False,
    now: float | None = None,
) -> bool:
    """Retire a lost review owner; the existing lease and queue own its continuation."""
    from app.application.agent_runtime.goal_admission import (
        INVENTORY_KEY,
        inventory_recovery_ready,
    )
    from app.application.agent_runtime.goal_verification_task import (
        _current_rows,
        _identity,
        compensable_verification,
        interrupted_verification,
        review_input_identity,
        verify_artifact_bytes,
    )
    from app.application.agent_runtime.verification_budget import (
        JOB_KEY,
        VERIFIER_VERSION,
        fold_runtime_time,
        record_runtime_time,
        time_budget_write,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers, goal_report_coverage
    from app.domain.task_lifecycle.agent_runtime_results import (
        classification_metadata,
        classify_runtime_result,
        hierarchy_report_verified,
        released_runtime_artifacts,
    )
    from app.infrastructure.xiaox.receipts import project_child_calls, resume_error

    observed = store.get(run_id)
    metadata = observed.metadata
    inventory = not observed.run.metadata.get(JOB_KEY) and bool(
        observed.run.metadata.get(INVENTORY_KEY)
    )
    job_key = INVENTORY_KEY if inventory else JOB_KEY
    kind = "inventory" if inventory else "verification"
    resumable_states = {"running", "frozen"} if inventory else {"pending", "needs_work"}
    job = observed.run.metadata.get(job_key) or {}
    current_time = time.time() if now is None else now
    if (
        observed.run.status not in {"planning", "running", "retrying"}
        or job.get("state")
        not in (
            {"running", "frozen"}
            if inventory
            else {"running", "pending", "needs_work", "verified", "blocked"}
        )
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
    checkpoint_valid = (
        inventory_recovery_ready(binding.run)
        if inventory
        else job.get("job_id") == _identity(binding.run, rows, job.get("output", ""))["job_id"]
    )
    if not checkpoint_valid or resume_error(store, binding, rows):
        return False
    verify_artifact_bytes(rows)
    # Only already observed active time survives a crash. A fresh receipt read
    # above must not charge offline time or reduce the original accumulated use.
    last_observed = max(
        datetime.fromisoformat(observed.run.updated_at).timestamp(),
        float(job.get("observed_at") or job.get("started_at") or 0),
    )

    def publication_guard(
        db: Session, run: AgentRun, current: dict[str, Any], credential_current: bool
    ) -> None:
        denied = store.publication_error_in_session(
            db,
            run,
            current,
            generation=metadata["generation"],
            credential_current=credential_current,
        )
        if denied is not None:
            # Full conversation validation ran before taking SQL write locks.
            # Recheck current authority/control within the original transaction.
            raise denied

    def recover(run: AgentRun, current: dict[str, Any]) -> None:
        checkpoint = run.metadata.get(job_key) or {}
        if (
            current.get("generation") != metadata.get("generation")
            or checkpoint.get("job_id") != job.get("job_id")
            or checkpoint.get("state") != job.get("state")
            or run.metadata.get("_xiaox_queued_request", {}) != pending
            or (run.metadata.get("runtime_requests", {}).get(worker_key) or {}).get("state")
            != "admitted"
            or model_unsettled(current)
            or (
                not inventory_recovery_ready(run)
                if inventory
                else checkpoint.get("job_id")
                != _identity(run, _current_rows(current), checkpoint.get("output", ""))["job_id"]
            )
        ):
            raise XiaoxBindingError("goal_verification_changed", "原核验检查点或请求已变化")
        current_rows = _current_rows(current)
        if not inventory and checkpoint["state"] != "running":
            report = run.metadata.get("runtime_goal_verification") or {}
            if (
                report.get("verifier_version") != VERIFIER_VERSION
                or report.get("report_digest") != checkpoint.get("report_digest")
                or report.get("report_digest")
                != canonical_digest(
                    {key: value for key, value in report.items() if key != "report_digest"}
                )
                or review_input_identity(report) != review_input_identity(checkpoint)
                or (
                    checkpoint["state"] == "verified"
                    and (
                        not goal_report_coverage(
                            run.metadata["runtime_goal_contract"],
                            current_rows,
                            checkpoint["output"],
                            goal_answers(run),
                            report,
                        )["completed"]
                        or not hierarchy_report_verified(run.metadata, current_rows, report)
                    )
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
        fold_runtime_time(store.repository, run, current)
        record_runtime_time(current, started, max(started, stopped))
        current.pop("active_started_at", None)
        if not inventory:
            interrupted_verification(run, current, cancelled=False)
        checkpoint["next_attempt_at"] = 0
        limit = float((current.get("runtime_config") or {}).get("max_active_seconds") or 0)
        if checkpoint["state"] != "verified" and (
            not math.isfinite(limit) or limit <= 0 or current["active_seconds"] >= limit
        ):
            checkpoint.update(state="blocked", terminal_code="runtime_budget_exhausted")
        compensating = checkpoint.get("state") == "needs_work"
        if compensating and not compensable_verification(run, current_rows):
            raise XiaoxBindingError("goal_verification_changed", "原核验缺口或剩余预算已变化")
        retryable = checkpoint.get("state") in resumable_states
        interrupted_code = f"goal_{kind}_interrupted"
        current.update(
            revoked=True,
            coordinator_active=False,
            token_hashes={},
            close_reason=interrupted_code,
        )
        result = {
            **base_runtime_result(run.run_id),
            "execution_state": "blocked",
            "exit_status": f"goal_{kind}_required",
            f"{kind}_state": checkpoint["state"],
            "retryable": retryable,
            "resume_required": retryable,
            "error_code": interrupted_code,
            "output": (
                "原独立核验资料已保留，将在原任务继续。"
                if retryable
                else "原核验资料已保留，原任务预算已耗尽。"
            ),
            **(
                {"terminal_code": checkpoint["terminal_code"]}
                if checkpoint.get("terminal_code")
                else {}
            ),
        }
        run.status = "blocked"
        run.error = ""
        if not inventory and checkpoint["state"] == "verified":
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
            return_queue_result(run, pending["request_key"], result)
        run.add_event(
            f"runtime.goal.{kind}.recovered",
            "原核验执行者已退出，保留原输入与已结算证据",
            {
                "job_id": checkpoint["job_id"],
                "generation": current["generation"],
            },
        )

    def requeue(run: AgentRun) -> None:
        checkpoint = run.metadata[job_key]
        if checkpoint["state"] in resumable_states:
            compensating = checkpoint["state"] == "needs_work"
            key = (
                f"{checkpoint['job_id']}_{checkpoint['generation']}"
                if inventory
                else f"{'compensate_' if compensating else ''}{checkpoint['job_id']}_{checkpoint['attempts']}"
            )
            if key in run.metadata["runtime_requests"]:
                raise XiaoxBindingError("binding_conflict", "原核验恢复请求已存在")
            if inventory:
                checkpoint["recovery_count"] += 1
            run.metadata["runtime_requests"][key] = {
                "digest": checkpoint["job_id"],
                "state": "admitted",
                "created_at": utc_now_iso(),
                "source": f"independent_goal_{'compensation' if compensating else kind}",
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

    if claimed:
        from app.application.agent_orchestrator.task_models import task_from_run
        from app.application.aiopen.service import api_key_execution_publication_scope
        from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
        from app.domain.task_lifecycle.control import SessionBook

        # Retire the lost owner before staging its original continuation. Both
        # legal state edges commit under the same existing queue lease/SQL
        # transaction; a failed second CAS rolls the parked receipt back too.
        previous = store.get(run_id).run
        current = copy.deepcopy(previous)
        with (
            time_budget_write(run_id),
            api_key_execution_publication_scope(
                current.metadata.get("runtime_context") or {}
            ) as credential_current,
            store.repository.transaction() as db,
        ):
            # Control commands acquire this run row before publishing a cancel
            # or pause. Hold the same queue -> run lock order while rechecking
            # controls, including commands that do not change the run payload.
            locked = (
                db.query(AgentRunRecord)
                .filter(AgentRunRecord.run_id == run_id)
                .update({AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False)
            )
            if locked != 1:
                raise XiaoxBindingError("binding_missing", "原核验任务已不存在")
            task = task_from_run(current)
            queued = db.get(AgentTaskExecutionRecord, run_id)
            if queued is None or (
                queued.user_id,
                str(queued.tenant_id or ""),
                queued.task_id,
            ) != (current.user_id, task.tenant_id, task.task_id):
                raise XiaoxBindingError("owner_changed", "原核验队列归属已变化")
            if SessionBook(db).get("agent", task.tenant_id, run_id).get("effects"):
                raise XiaoxBindingError("reconciliation_required", "原业务效果尚未核对，未恢复队列")
            publication_guard(db, current, current.metadata["xiaox_runtime"], credential_current)
            recover(current, current.metadata["xiaox_runtime"])
            if not store.repository.save_if_unchanged_in_session(db, current, previous):
                raise XiaoxBindingError("binding_conflict", "原核验执行权已变化，未恢复队列")
            if current.metadata[job_key]["state"] in resumable_states:
                parked = copy.deepcopy(current)
                requeue(current)
                if not store.repository.save_if_unchanged_in_session(db, current, parked):
                    raise XiaoxBindingError("binding_conflict", "原核验队列已变化，恢复事务已回滚")
    else:
        store.update(run_id, recover, guard=publication_guard)
    return True
