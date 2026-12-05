"""Plan the next safe code/review/QA attempt from durable remediation evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Dict, Optional, Tuple

from modstore_server import (
    self_maintenance_para_merge_remediation,
    self_maintenance_remediation_lineage,
)
from modstore_server import self_maintenance_retort_remediation as retort_remediation
from modstore_server.mac_control_delegate import maintenance_control_exists
from modstore_server.operational_errors import RECOVERABLE_ERRORS

from . import config
from . import memory as memory_domain
from . import store


def settle_rejected_legacy_dispatch(memory: Dict[str, Any], user_id: int) -> bool:
    """Recover a confirmed pre-admission refusal without issuing a second dispatch."""
    pending = memory.get("pending_execution")
    if (
        memory.get("execution_state_unavailable")
        or not isinstance(pending, dict)
        or pending.get("user_id") != user_id
        or pending.get("state") != "waiting_reconciliation"
        or pending.get("step") != "code"
        or pending.get("employee_id") != "vibe-coding-maintainer"
        or pending.get("steps") != []
        or pending.get("task_id")
        or pending.get("code_task_id")
    ):
        return False
    request_id = str(pending.get("request_id") or "")
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        return False

    from modstore_server.para_delegate_handler import _outbox_dir

    try:
        matches = list(_outbox_dir().glob(f"*-{request_id}.json"))
        if len(matches) != 1 or matches[0].is_symlink() or matches[0].stat().st_size > 1048576:
            return False
        receipt = json.loads(matches[0].read_text(encoding="utf-8"))
    except RECOVERABLE_ERRORS:
        return False
    if not isinstance(receipt, dict):
        return False
    response = receipt.get("para_response")
    raw = receipt.get("raw_input")
    if (
        receipt.get("request_id") != request_id
        or receipt.get("employee_id") != pending["employee_id"]
        or receipt.get("para_task_id")
        or not isinstance(receipt.get("para_payload"), dict)
        or not isinstance(raw, dict)
        or raw.get("request_id") != request_id
        or not isinstance(response, dict)
        or response.get("http_status") != 401
        or response.get("error") != "service_token_invalid"
        or response.get("task_id")
        or response.get("subtask_id")
    ):
        return False

    pending.update(
        state="settled",
        steps=[{
            "step": "code",
            "employee_id": pending["employee_id"],
            "ok": False,
            "error": "service_token_invalid",
            "status": "failed",
            "para": {"task_id": None, "request_id": request_id},
            "requires_reconciliation": False,
        }],
    )
    return True


def _pending_execution_candidate(memory: Dict[str, Any], user_id: int) -> Optional[Dict[str, Any]]:
    """Resume the original durable step, never a fresh task after a lost acknowledgement."""
    pending = memory.get("pending_execution")
    if memory.get("execution_state_unavailable"):
        raise ValueError("execution_state_unavailable")
    if pending is None:
        return None
    employees = {
        "code": "vibe-coding-maintainer",
        "review": "change-request-auditor",
        "qa": "test-qa-runner",
    }
    if not isinstance(pending, dict) or pending.get("user_id") != user_id:
        raise ValueError("pending_execution_actor_mismatch")
    step = pending.get("step")
    steps = pending.get("steps")
    scope = pending.get("scope_steps")
    final_states = {"finalizing", "finalized", "recording_outcome"}
    settled = pending.get("state") == "settled" or pending.get("state") in final_states
    order = list(employees)
    if (
        step not in order
        or scope not in [order[index:] for index in range(len(order))]
        or pending.get("employee_id") != employees[step]
        or not re.fullmatch(r"[0-9a-f]{32}", str(pending.get("request_id") or ""))
        or not str(pending.get("run_id") or "").strip()
        or pending.get("state")
        not in {"dispatching", "waiting_reconciliation", "settled"} | final_states
        or not isinstance(steps, list)
        or not all(isinstance(row, dict) and isinstance(row.get("para", {}), dict) for row in steps)
    ):
        raise ValueError("pending_execution_identity_unavailable")
    if step not in scope:
        raise ValueError("pending_execution_scope_mismatch")
    expected = scope[: scope.index(step) + int(settled)]
    if [row.get("step") for row in steps] != expected or any(
        row.get("ok") is not True for row in (steps[:-1] if settled else steps)
    ):
        raise ValueError("pending_execution_predecessor_mismatch")
    mac_resume = not settled and pending.get("mac_control") is True
    if (not settled or steps[-1].get("ok") is True) and not (
        pending.get("task_id") or (
            mac_resume and maintenance_control_exists(pending["employee_id"], pending["request_id"], user_id)
        )
    ):
        raise ValueError("pending_execution_task_unavailable")
    code_step = next((row for row in steps if row.get("step") == "code"), None)
    if code_step is not None:
        code = code_step.get("para") or {}
        if not isinstance(code, dict) or (
            pending.get("code_task_id") != code.get("task_id")
            or pending.get("branch") != code.get("branch")
        ):
            raise ValueError("pending_execution_code_identity_mismatch")
    if step != "code" and (not pending.get("code_task_id") or not pending.get("branch")):
        raise ValueError("pending_execution_code_identity_unavailable")
    if settled and (
        type(steps[-1].get("ok")) is not bool
        or steps[-1].get("requires_reconciliation")
        or (steps[-1].get("para") or {}).get("task_id") != (pending.get("task_id") or None)
    ):
        raise ValueError("pending_execution_terminal_mismatch")
    if pending.get("state") in final_states:
        if pending["state"] == "finalizing" and isinstance(pending.get("final_record"), dict):
            original = pending["final_record"]
            if (
                original.get("run_id") == pending.get("final_run_id")
                and original.get("phase") == "complete"
                and original.get("para_task_id") == pending.get("code_task_id")
                and original.get("branch") == pending.get("branch")
                and isinstance(pending.get("final_steps"), list)
                and original.get("steps") == pending["final_steps"]
                and pending["final_steps"][: len(steps)] == steps
                and isinstance(pending.get("final_gate"), dict)
                and isinstance(pending.get("final_policy_progress"), dict)
                and (
                    original.get("status") == "completed"
                    and pending["final_steps"] == steps
                    or original.get("status") == "failed"
                    and pending["final_policy_progress"].get("stage") == "before_policy"
                )
            ):
                return {"reason": "resume_finalizing_execution"}
        final = pending.get("final_outcome")
        last = memory.get("last_run")
        if (
            pending["state"] == "finalizing"
            or not isinstance(final, dict)
            or not isinstance(pending.get("final_gate"), dict)
            or not pending.get("final_run_id")
            or final.get("run_id") != pending.get("final_run_id")
            or final.get("phase") != "complete"
            or final.get("para_task_id") != pending.get("code_task_id")
            or final.get("branch") != pending.get("branch")
            or not isinstance(pending.get("final_steps"), list)
            or pending["final_steps"][: len(steps)] != steps
            or final.get("steps") != pending["final_steps"]
            or not isinstance(final.get("policy_decision"), dict)
        ):
            raise ValueError("pending_finalization_requires_reconciliation")
        recorded = (
            isinstance(last, dict)
            and all(
                last.get(key) == final.get(key)
                for key in ("run_id", "branch", "para_task_id", "status")
            )
            and last.get("action") == final["policy_decision"].get("action")
        )
        if isinstance(last, dict) and recorded and pending.get("outcome_recoverable") is True:
            recorded = (
                last.get("outcome_projection_id")
                == hashlib.sha256(
                    store._dumps_ledger([final, pending["final_gate"]]).encode()
                ).hexdigest()
            )
        if (
            pending["state"] == "recording_outcome"
            and not recorded
            and pending.get("outcome_recoverable") is not True
        ):
            raise ValueError("pending_outcome_requires_reconciliation")
        return {
            "reason": "resume_finalized_execution",
            "final_outcome": final,
            "outcome_recorded": recorded,
        }
    remaining = scope[scope.index(step) + int(settled) :]
    if settled and steps[-1]["ok"] is False:
        remaining = []  # Persist the observed failure before allowing a new repair.
    return {
        "reason": "resume_pending_execution",
        "failed_run_id": pending["run_id"],
        "failed_steps": remaining,
        "branch": pending.get("branch"),
        "para_task_id": pending.get("code_task_id"),
        "confirmed_steps": steps,
        "scope_steps": scope,
        "pending_execution": None if settled else {**pending, "mac_control_resume": mac_resume},
        "settled_execution": settled,
    }


def _resume_review_qa_candidate(
    memory: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    if not config._env_bool("MODSTORE_SELF_MAINTENANCE_RESUME_REVIEW_QA", True):
        return None
    if not isinstance(memory, dict):
        return None
    max_retries = int(os.environ.get("MODSTORE_SELF_MAINTENANCE_MAX_RETRIES") or "3")
    open_items_raw = memory.get("open_items")
    enqueue_success_keys: set[str] = set()
    if isinstance(open_items_raw, list):
        over_retry_items = []
        for item in open_items_raw:
            if (
                isinstance(item, dict)
                and item.get("kind") == "failed_steps"
                and (int(item.get("retry_count") or 1) >= max_retries)
            ):
                over_retry_items.append(item)
        if over_retry_items:
            try:
                from modstore_server.human_uncertainty_queue import (
                    enqueue_uncertain_item,
                )

                for item in over_retry_items:
                    steps = memory_domain._open_item_steps(item)
                    item_identity = memory_domain._failed_open_item_identity(item)
                    if "code" in steps:
                        config.logger.warning(
                            "open_item identity=%s exceeded max_retries=%d, steps include code, will retry code remediation",
                            item_identity,
                            max_retries,
                        )
                        continue
                    config.logger.warning(
                        "open_item identity=%s exceeded max_retries=%d, escalating to human review",
                        item_identity,
                        max_retries,
                    )
                    try:
                        result = enqueue_uncertain_item(
                            context={
                                "run_id": item.get("run_id"),
                                "failed_steps": steps,
                                "retry_count": item.get("retry_count"),
                                "branch": item.get("branch"),
                                "para_task_id": item.get("para_task_id"),
                            },
                            decision={
                                "action": "await_human_strategy_approval",
                                "reason": "max_retries_exceeded",
                            },
                            reason=f"self-maintenance step {steps} failed {item.get('retry_count')} times, exceeded max retries",
                        )
                        if result.get("queued") or result.get("reason") == "duplicate":
                            item["escalated"] = True
                            enqueue_success_keys.add(item_identity)
                            config.logger.info(
                                "successfully enqueued escalated item identity=%s to human queue",
                                item_identity,
                            )
                        else:
                            config.logger.warning(
                                "failed to enqueue escalated item identity=%s to human queue, will retry next loop",
                                item_identity,
                            )
                    except RECOVERABLE_ERRORS as exc:
                        config.logger.warning(
                            "failed to enqueue escalated item identity=%s to human queue: %s, will retry next loop",
                            item_identity,
                            exc,
                        )
            except RECOVERABLE_ERRORS as exc:
                config.logger.warning("failed to import human uncertainty queue: %s", exc)
        if enqueue_success_keys:
            memory["open_items"] = [
                item
                for item in open_items_raw
                if not (
                    isinstance(item, dict)
                    and item.get("kind") == "failed_steps"
                    and (int(item.get("retry_count") or 1) >= max_retries)
                    and ("code" not in memory_domain._open_item_steps(item))
                    and (memory_domain._failed_open_item_identity(item) in enqueue_success_keys)
                )
            ]
        else:
            memory["open_items"] = open_items_raw
    if isinstance(open_items_raw, list):
        for item in reversed(open_items_raw):
            if not isinstance(item, dict):
                continue
            if item.get("kind") != "kb_schema_retry":
                continue
            if item.get("escalated"):
                continue
            config.logger.info(
                "kb_schema_retry: resuming fresh code step for run_id=%s retry_count=%d",
                item.get("run_id"),
                int(item.get("retry_count") or 0),
            )
            return None
    last_decision = memory.get("last_policy_decision")
    last_reason = str(last_decision.get("reason") or "") if isinstance(last_decision, dict) else ""
    if last_reason == "review_or_qa_reported_risk":
        return None
    if last_reason in {"employee_step_failed", "loop_not_completed"}:
        pass
    open_items = memory.get("open_items")
    recent_runs = memory.get("recent_runs")
    if not isinstance(open_items, list) or not isinstance(recent_runs, list):
        return None
    for item in reversed(open_items):
        if not isinstance(item, dict) or item.get("kind") != "failed_steps":
            continue
        failed_steps = item.get("steps")
        if not isinstance(failed_steps, list) or "code" not in failed_steps:
            continue
        retry_count = int(item.get("retry_count") or 1)
        if retry_count >= max_retries:
            continue
        if not item.get("branch") and (not item.get("para_task_id")):
            return None
        branch = str(item.get("branch") or "").strip()
        para_task_id = str(item.get("para_task_id") or "").strip()
        run_id = str(item.get("run_id") or "").strip()
        if branch and para_task_id:
            return {
                "branch": branch,
                "failed_run_id": run_id,
                "failed_steps": list(failed_steps),
                "para_task_id": para_task_id,
                "reason": "resume_failed_code_step",
            }
    for item in reversed(open_items):
        if not isinstance(item, dict) or item.get("kind") not in {
            "automated_remediation",
            "human_strategy_approval",
        }:
            continue
        reason = self_maintenance_remediation_lineage.normalize_automated_remediation_reason(
            memory, item
        )
        resume_plan = self_maintenance_remediation_lineage.automated_remediation_resume_plan(reason)
        if resume_plan is None:
            continue
        failed_steps, continue_existing_code_task = resume_plan
        if "code" not in failed_steps:
            continue
        branch = str(item.get("branch") or "").strip()
        para_task_id = str(item.get("task_id") or item.get("para_task_id") or "").strip()
        if not branch or not para_task_id:
            continue
        candidate: Dict[str, Any] = {
            "branch": branch,
            "failed_run_id": str(item.get("run_id") or "").strip(),
            "failed_steps": list(failed_steps),
            "para_task_id": para_task_id,
            "reason": "resume_automated_remediation_candidate",
        }
        if reason.startswith("para_merge_"):
            candidate["remediation_feedback"] = str(item.get("detail") or "")[:4000]
            candidate["remediation_reason"] = reason
        elif reason == retort_remediation.RETORT_SCOPE_REASON:
            candidate["remediation_feedback"] = str(item.get("detail") or "")[:4000]
            candidate["remediation_reason"] = reason
        if continue_existing_code_task:
            if reason.startswith("para_merge_"):
                if self_maintenance_para_merge_remediation.para_merge_resume_pins_rejected_branch(
                    item
                ):
                    candidate["continue_existing_code_task"] = True
            elif not item.get("resume_from_clean_baseline"):
                candidate["continue_existing_code_task"] = True
        return candidate
    for item in reversed(open_items):
        if not isinstance(item, dict) or item.get("kind") not in {
            "automated_remediation",
            "human_strategy_approval",
        }:
            continue
        ai_review_candidate = (
            self_maintenance_para_merge_remediation.resume_candidate_from_para_ai_review_item(
                memory, item
            )
        )
        if ai_review_candidate is not None:
            return ai_review_candidate
    review_failed_run_ids = set()
    for item in open_items:
        if not isinstance(item, dict) or item.get("kind") != "failed_steps":
            continue
        review_steps = item.get("steps")
        if not isinstance(review_steps, list):
            continue
        if any((str(step) in {"review", "qa"} for step in review_steps)):
            run_id = str(item.get("run_id") or "")
            if run_id:
                review_failed_run_ids.add((run_id, tuple((str(step) for step in review_steps))))
    for run in reversed(recent_runs):
        if not isinstance(run, dict):
            continue
        run_id = str(run.get("run_id") or "")
        matched_steps = None
        for candidate_run_id, candidate_steps in review_failed_run_ids:
            if run_id == candidate_run_id:
                matched_steps = candidate_steps
                break
        if matched_steps is None:
            continue
        branch = str(run.get("branch") or "").strip()
        para_task_id = str(run.get("para_task_id") or "").strip()
        if branch and para_task_id:
            return {
                "branch": branch,
                "failed_run_id": run_id,
                "failed_steps": list(matched_steps),
                "para_task_id": para_task_id,
                "reason": "resume_failed_review_or_qa",
            }
    for item in reversed(open_items):
        if not isinstance(item, dict) or item.get("kind") not in {
            "automated_remediation",
            "human_strategy_approval",
        }:
            continue
        reason = self_maintenance_remediation_lineage.normalize_automated_remediation_reason(
            memory, item
        )
        ai_review_candidate = (
            self_maintenance_para_merge_remediation.resume_candidate_from_para_ai_review_item(
                memory, item
            )
        )
        if ai_review_candidate is not None:
            return ai_review_candidate
        if reason in {
            "auto_merge_safety_score_v2_too_low",
            "auto_merge_safety_score_v3_too_low",
            "risk_score_v3_below_threshold_or_blocked",
        }:
            branch = str(item.get("branch") or "").strip()
            para_task_id = str(item.get("task_id") or item.get("para_task_id") or "").strip()
            run_id = str(item.get("run_id") or "").strip()
            if branch and para_task_id:
                return {
                    "branch": branch,
                    "continue_existing_code_task": True,
                    "failed_run_id": run_id,
                    "failed_steps": ["code"],
                    "para_task_id": para_task_id,
                    "reason": "resume_safety_score_remediation",
                }
            continue
        resume_plan = self_maintenance_remediation_lineage.automated_remediation_resume_plan(reason)
        if resume_plan is None:
            continue
        failed_steps, continue_existing_code_task = resume_plan
        branch = str(item.get("branch") or "").strip()
        para_task_id = str(item.get("task_id") or item.get("para_task_id") or "").strip()
        run_id = str(item.get("run_id") or "").strip()
        if branch and para_task_id:
            remediation_candidate: Dict[str, Any] = {
                "branch": branch,
                "failed_run_id": run_id,
                "failed_steps": list(failed_steps),
                "para_task_id": para_task_id,
                "reason": "resume_automated_remediation_candidate",
            }
            if reason.startswith("para_merge_"):
                remediation_candidate["remediation_feedback"] = str(item.get("detail") or "")[:4000]
                remediation_candidate["remediation_reason"] = reason
            elif reason == retort_remediation.RETORT_SCOPE_REASON:
                remediation_candidate["remediation_feedback"] = str(item.get("detail") or "")[:4000]
                remediation_candidate["remediation_reason"] = reason
            if continue_existing_code_task:
                if reason.startswith("para_merge_"):
                    if self_maintenance_para_merge_remediation.para_merge_resume_pins_rejected_branch(
                        item
                    ):
                        remediation_candidate["continue_existing_code_task"] = True
                elif not item.get("resume_from_clean_baseline"):
                    remediation_candidate["continue_existing_code_task"] = True
            return remediation_candidate
    return None


def _resume_steps(
    resume_candidate: Optional[Dict[str, Any]],
) -> set[str]:
    """Return the failed step and every downstream step that must be rerun."""
    if not resume_candidate:
        return {"code", "review", "qa"}
    failed = {str(item) for item in resume_candidate.get("failed_steps") or []}
    if "code" in failed:
        return {"code", "review", "qa"}
    if "review" in failed:
        return {"review", "qa"}
    if "qa" in failed:
        return {"qa"}
    return set()


def _resume_dispatch_context(
    resume_candidate: Optional[Dict[str, Any]],
    steps_to_run: set[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Choose the Para task id and base branch for a resumed loop.

    Code retries must use a fresh Para task. A score remediation still keeps
    the prior candidate branch as its base so the production fix survives.
    A merge-review rejection starts from the configured clean base and treats
    the rejected branch as reference only; otherwise each rejection compounds
    the previous diff until the reviewer can never accept it. Review/QA-only
    retries keep the original task and branch for evidence.
    """
    if not resume_candidate:
        return (None, None)
    para_task_id = str(resume_candidate.get("para_task_id") or "").strip() or None
    code_branch = str(resume_candidate.get("branch") or "").strip() or None
    if "code" not in steps_to_run or resume_candidate.get("reason") == "resume_pending_execution":
        return (para_task_id, code_branch)
    if resume_candidate.get("continue_existing_code_task"):
        return (None, code_branch)
    return (None, None)
