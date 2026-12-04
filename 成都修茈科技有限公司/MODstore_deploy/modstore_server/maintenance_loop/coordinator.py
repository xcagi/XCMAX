"""Compose one leased maintenance transaction from explicit runtime services."""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from modstore_server import platform_llm_scope
from modstore_server import self_maintenance_remediation_lineage as lineage
from modstore_server import self_maintenance_retort_remediation as retort_remediation
from modstore_server.customer_issue_delivery_contract import execution_requires_reconciliation
from modstore_server.operational_errors import RECOVERABLE_ERRORS

from . import config, resume
from .runtime_dependencies import (
    RuntimeExecution,
    RuntimePolicy,
    RuntimePrompts,
    RuntimeRecovery,
    RuntimeState,
)


@dataclass
class _RunContext:
    run_id: str
    started_at: datetime
    triggered_by: str
    gate: Dict[str, Any]
    memory: Dict[str, Any]
    user_id: int
    resume_candidate: Optional[Dict[str, Any]]
    para_task_id: Optional[str]
    branch: Optional[str]
    steps: List[Dict[str, Any]] = field(default_factory=list)
    scope_steps: List[str] = field(default_factory=lambda: ["code", "review", "qa"])


class _DotMailboxConfigurationError(ValueError):
    """Cloud routing is enabled but no cloud device can be addressed."""


def _dot_mailbox_code_extra(
    extra: Dict[str, Any], *, run_id: str, employee_id: str
) -> Dict[str, Any]:
    """Route the code step to the dot/GitHub mailbox executor when configured.

    dot only accepts control tasks whose title starts with ``[xcmax:<32hex>:<32hex>]``.
    Keeping the routing here leaves the default Mac dispatch and other employees untouched.
    """
    if not config._env_bool("MODSTORE_SELF_MAINTENANCE_DOT_MAILBOX", False):
        return extra
    device_id = os.environ.get("MODSTORE_SELF_MAINTENANCE_DEVICE_ID", "").strip()
    if not device_id:
        raise _DotMailboxConfigurationError(
            "MODSTORE_SELF_MAINTENANCE_DEVICE_ID is required for dot mailbox routing"
        )
    run_hex = re.sub(r"[^0-9a-f]", "", str(run_id).lower())[:32].ljust(32, "0")
    return {
        **extra,
        "device_id": device_id,
        "title": f"[xcmax:{run_hex}:{uuid.uuid4().hex}] {employee_id}",
        "tool_name": os.environ.get("MODSTORE_SELF_MAINTENANCE_TOOL") or "dolt",
    }


class MaintenanceRuntime:
    """Own transaction dependencies; all mutable run state stays in a local context."""

    def __init__(
        self,
        *,
        state: Optional[RuntimeState] = None,
        recovery: Optional[RuntimeRecovery] = None,
        policy: Optional[RuntimePolicy] = None,
        execution: Optional[RuntimeExecution] = None,
        prompts: Optional[RuntimePrompts] = None,
        now: Optional[Callable[[], datetime]] = None,
        new_run_id: Optional[Callable[[], str]] = None,
    ) -> None:
        self.state = state if state is not None else RuntimeState.configured()
        self.recovery = recovery if recovery is not None else RuntimeRecovery.configured()
        self.policy = policy if policy is not None else RuntimePolicy.configured()
        self.execution = execution if execution is not None else RuntimeExecution.configured()
        self.prompts = prompts if prompts is not None else RuntimePrompts.configured()
        self.now = now if now is not None else config._utc_now
        self.new_run_id = new_run_id if new_run_id is not None else lambda: str(uuid.uuid4())

    @platform_llm_scope.platform_llm_scoped
    def run(
        self,
        *,
        triggered_by: str = "manual",
        force: bool = False,
        reason: Optional[str] = None,
        remediation_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Acquire the process lease before recovery, admission, or employee dispatch."""
        with self.state.lease() as acquired:
            if acquired:
                return self._run_unlocked(
                    triggered_by=triggered_by,
                    force=force,
                    reason=reason,
                    remediation_context=remediation_context,
                )
            record = {
                "created_at": config._iso(self.now()),
                "force": force,
                "phase": "skip",
                "reason": reason,
                "run_id": self.new_run_id(),
                "status": "skipped_active_lease",
                "triggered_by": triggered_by,
            }
            record.update(lineage.remediation_lineage_fields(remediation_context))
            self.state.append(record)
            return record

    def _run_unlocked(
        self,
        *,
        triggered_by: str,
        force: bool,
        reason: Optional[str],
        remediation_context: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        self.recovery.stale_runs(exclusive_lease_reacquired=True)
        run_id = self.new_run_id()
        started_at = self.now()
        gate = self.policy.admit(force=force, triggered_by=triggered_by)
        self.state.ensure_baseline()
        if not gate.get("should_run"):
            # Admission throttles new code work, not the exact already accepted
            # merge's readback. Disabled/provenance/metrics gates still stop it.
            recovery = {}
            if gate.get("reason") in {"cooldown", "below_threshold"}:
                memory = self.state.load_memory()
                try:
                    candidate = resume._pending_execution_candidate(
                        memory, self.policy.actor_user_id()
                    )
                except ValueError:
                    candidate = None
                final = self._recover_final_outcome(memory, candidate)
                if final is not None:
                    return final
                recovery = self._recover_memory(memory)
            record = {
                "created_at": config._iso(started_at),
                "force": force,
                "gate": gate,
                "phase": "skip",
                "reason": reason,
                "run_id": run_id,
                "status": f"skipped_{gate.get('reason')}",
                "triggered_by": triggered_by,
                **recovery,
            }
            record.update(lineage.remediation_lineage_fields(remediation_context))
            self.state.append(record)
            return record
        user_id = self.policy.actor_user_id()
        memory = self.state.load_memory()
        try:
            pending_candidate = resume._pending_execution_candidate(memory, user_id)
        except ValueError as exc:
            if (
                str(exc) == "pending_execution_task_unavailable"
                and resume.settle_rejected_legacy_dispatch(memory, user_id)
            ):
                pending_candidate = resume._pending_execution_candidate(memory, user_id)
                self.state.write_memory(memory)
            else:
                return self._record_reconciliation_block(exc, run_id, started_at, triggered_by)
        final = self._recover_final_outcome(memory, pending_candidate)
        if final is not None:
            return final
        reconciliations = self._recover_memory(memory)
        candidate = pending_candidate or (
            lineage.resume_candidate_from_context(memory, remediation_context)
            if remediation_context
            else resume._resume_review_qa_candidate(memory)
        )
        if remediation_context and candidate is None:
            record = lineage.unavailable_context_record(
                created_at=config._iso(started_at),
                force=force,
                gate=gate,
                remediation_context=remediation_context,
                run_id=run_id,
                triggered_by=triggered_by,
            )
            self.state.append(record)
            return record
        start_record = {
            "created_at": config._iso(started_at),
            "force": force,
            "gate": gate,
            "memory_path": str(self.state.memory_path()),
            "phase": "start",
            "reason": reason,
            "run_id": run_id,
            "started_at": config._iso(started_at),
            "status": "running",
            "triggered_by": triggered_by,
            "user_id": user_id,
            "runtime_provenance": gate.get("runtime_provenance"),
            **reconciliations,
        }
        start_record.update(lineage.remediation_lineage_fields(remediation_context))
        if candidate:
            start_record["resume_candidate"] = candidate
        self.state.append(start_record)
        resume_steps = resume._resume_steps(candidate)
        task_id, branch = resume._resume_dispatch_context(candidate, resume_steps)
        steps_to_run = sorted(resume_steps)
        context = _RunContext(
            run_id=run_id,
            started_at=started_at,
            triggered_by=triggered_by,
            gate=gate,
            memory=memory,
            user_id=user_id,
            resume_candidate=candidate,
            para_task_id=task_id,
            branch=branch,
            steps=list((pending_candidate or {}).get("confirmed_steps") or []),
            scope_steps=(pending_candidate or {}).get("scope_steps")
            or [step for step in ("code", "review", "qa") if step in resume_steps],
        )
        try:
            return self._execute(context, self._plan(context, steps_to_run))
        except _DotMailboxConfigurationError as exc:
            return self._finish(
                context, status="failed", extra={"error": str(exc), "failed_step": "code"}
            )
        except RECOVERABLE_ERRORS as exc:
            config.logger.exception("self-maintenance loop failed")
            return self._finish(context, status="failed", extra={"error": str(exc)})

    def _record_reconciliation_block(
        self, exc: ValueError, run_id: str, started_at: datetime, triggered_by: str
    ) -> Dict[str, Any]:
        # A lost POST response or unreadable journal cannot authorize another POST.
        public_reason = next(
            (
                code
                for code in (
                    "execution_state_unavailable",
                    "pending_execution_actor_mismatch",
                    "pending_execution_identity_unavailable",
                    "pending_execution_scope_mismatch",
                    "pending_execution_predecessor_mismatch",
                    "pending_execution_task_unavailable",
                    "pending_execution_code_identity_mismatch",
                    "pending_execution_code_identity_unavailable",
                    "pending_execution_terminal_mismatch",
                    "pending_finalization_requires_reconciliation",
                    "pending_outcome_requires_reconciliation",
                )
                if code == str(exc)
            ),
            "pending_execution_identity_unavailable",
        )
        record = {
            "created_at": config._iso(started_at),
            "phase": "skip",
            "run_id": run_id,
            "status": "waiting_reconciliation",
            "reason": "pending_execution_identity_unavailable",
            "reconciliation_reason": public_reason,
            "triggered_by": triggered_by,
            "requires_reconciliation": True,
        }
        self.state.append(record)
        return record

    def _recover_final_outcome(self, memory: dict, candidate: Optional[dict]) -> Optional[dict]:
        if candidate and candidate.get("final_outcome"):
            final: dict[str, Any] = candidate["final_outcome"]
            if not isinstance(final, dict):
                raise ValueError("pending_finalization_requires_reconciliation")
            if candidate["outcome_recorded"]:
                self._clear_execution_checkpoint(memory)
                return final
            return self._record_final_outcome(memory, final)
        if candidate and candidate.get("reason") == "resume_finalizing_execution":
            pending = memory["pending_execution"]
            try:
                if self.policy.recover is None:
                    raise ValueError("final_policy_recovery_unavailable")
                policy = self.policy.recover(
                    pending=pending,
                    checkpoint=lambda progress: self._checkpoint_final_policy(memory, progress),
                )
                final = self._final_policy_record(pending["final_record"], policy)
                pending.update(state="finalized", final_outcome=final)
                self.state.write_memory(memory)
                return self._record_final_outcome(memory, final)
            except RECOVERABLE_ERRORS as exc:
                record = {
                    "created_at": config._iso(self.now()),
                    "phase": "skip",
                    "run_id": pending["final_run_id"],
                    "status": "waiting_reconciliation",
                    "reason": "pending_finalization_requires_reconciliation",
                    "reconciliation_error_type": type(exc).__name__,
                    "requires_reconciliation": True,
                }
                self.state.append(record)
                return record
        return None

    def _recover_memory(self, memory: Dict[str, Any]) -> Dict[str, Any]:
        merge = self.recovery.requested_merges(memory)
        retort = self.recovery.retort_scope(memory)
        absorbed = self.recovery.absorbed_merges(
            memory,
            base_branch=os.environ.get("MODSTORE_PARA_BRANCH", "").strip() or "main",
        )
        if merge.get("changed") or retort.get("changed") or absorbed.get("changed"):
            self.state.write_memory(memory)
        evidence = {}
        if any(merge.values()):
            evidence["merge_reconciliation"] = merge
        if retort.get("changed"):
            evidence["retort_scope_reconciliation"] = retort
        if absorbed.get("changed"):
            evidence["absorbed_para_merge_reconciliation"] = absorbed
        return evidence

    def _plan(self, context: _RunContext, steps_to_run: List[str]) -> list:
        plan = []
        if "code" in steps_to_run:
            extra: Dict[str, Any] = {"allow_medium_risk": True, "skip_path_guard": True}
            extra = _dot_mailbox_code_extra(
                extra, run_id=context.run_id, employee_id="vibe-coding-maintainer"
            )
            if context.resume_candidate and context.resume_candidate.get(
                "continue_existing_code_task"
            ):
                extra["branch"] = context.branch
            plan.append(
                (
                    "vibe-coding-maintainer",
                    "code",
                    self.prompts.code(
                        context.run_id,
                        context.gate,
                        context.memory,
                        context.resume_candidate,
                    ),
                    extra,
                )
            )
        for step, employee_id in (
            ("review", "change-request-auditor"),
            ("qa", "test-qa-runner"),
        ):
            if step in steps_to_run:
                extra = {
                    "allow_medium_risk": True,
                    "report_only": True,
                    "wait_timeout_sec": config._env_int(
                        "MODSTORE_SELF_MAINTENANCE_REPORT_TIMEOUT_SEC", 1800
                    ),
                }
                if step == "review":
                    extra["skip_path_guard"] = True
                plan.append((employee_id, step, "", extra))
        return plan

    def _execute(self, context: _RunContext, plan: list) -> Dict[str, Any]:
        if context.steps and context.steps[-1].get("ok") is False:
            return self._finish(
                context,
                status="failed",
                extra={
                    "error": context.steps[-1].get("error"),
                    "failed_step": context.steps[-1].get("step"),
                },
            )
        for employee_id, step_name, task_text, extra in plan:
            if step_name == "review":
                task_text = self.prompts.review(context.run_id, context.branch, context.memory)
            elif step_name == "qa":
                task_text = self.prompts.qa(context.run_id, context.branch, context.memory)
            if context.para_task_id and step_name == "code":
                extra = {**extra, "para_task_id": context.para_task_id}
            elif context.para_task_id:
                extra = {
                    **extra,
                    "review_base_branch": os.environ.get("MODSTORE_PARA_BRANCH"),
                    "review_repo_url": os.environ.get("MODSTORE_PARA_REPO_URL"),
                    "review_target_branch": context.branch,
                    "review_target_para_task_id": context.para_task_id,
                }
            pending = (context.resume_candidate or {}).get("pending_execution")
            if isinstance(pending, dict) and pending.get("step") == step_name:
                extra = {
                    **extra,
                    "para_task_id": pending["task_id"],
                    "request_id": pending.get("request_id"),
                }
            if step_name == "review" and not extra.get("para_task_id"):
                stopped = self._check_code_knowledge(context)
                if stopped is not None:
                    return stopped
                stopped = self._retort_stop(context, employee_id)
                if stopped is not None:
                    return stopped
            record = self._dispatch_step(context, employee_id, step_name, task_text, extra)
            if not record["ok"]:
                return self._finish(
                    context,
                    status=(
                        "waiting_reconciliation" if record["requires_reconciliation"] else "failed"
                    ),
                    extra={"error": record["error"], "failed_step": step_name},
                )
        return self._finish(context, status="completed")

    def _check_code_knowledge(self, context: _RunContext) -> Optional[Dict[str, Any]]:
        if not context.branch:
            return None
        early_kb = self.execution.validate_knowledge(run_id=context.run_id, branch=context.branch)
        if (
            isinstance(early_kb, dict)
            and not early_kb.get("ok")
            and early_kb.get("reason") == "kb_json_schema_validation_failed"
            and isinstance(early_kb.get("kb_validation"), dict)
        ):
            rejected = self.execution.reject_knowledge(
                run_id=context.run_id,
                branch=context.branch,
                para_task_id=context.para_task_id,
                kb_validation=early_kb["kb_validation"],
                steps=context.steps,
                gate=context.gate,
                triggered_by=context.triggered_by,
                started_at=context.started_at,
            )
            self._clear_execution_checkpoint(context.memory)
            return rejected
        return None

    def _clear_execution_checkpoint(self, owned_memory: Dict[str, Any]) -> None:
        memory = self.state.load_memory()
        if memory.get("execution_state_unavailable"):
            raise RuntimeError("execution_state_unavailable")
        pending = memory.get("pending_execution") or {}
        owned = owned_memory.get("pending_execution") or {}
        if owned.get("request_id") and pending.get("request_id") == owned["request_id"]:
            memory.pop("pending_execution", None)
            self.state.write_memory(memory)

    def _record_final_outcome(
        self, memory: Dict[str, Any], final: Dict[str, Any]
    ) -> Dict[str, Any]:
        pending = memory["pending_execution"]
        pending["state"] = "recording_outcome"
        pending["outcome_recoverable"] = self.state.outcome_recoverable
        self.state.write_memory(memory)
        if self.state.recorded_outcome is None or not self.state.recorded_outcome(final):
            self.state.append(final)
        self.state.record_outcome(final, pending["final_gate"])
        self._clear_execution_checkpoint(memory)
        return final

    def _checkpoint_final_policy(self, memory: Dict[str, Any], progress: dict) -> None:
        pending = memory["pending_execution"]
        pending["final_policy_progress"] = {
            **progress,
            "binding": {
                key: pending.get(key)
                for key in ("final_run_id", "user_id", "request_id", "code_task_id", "branch")
            },
        }
        self.state.write_memory(memory)

    @staticmethod
    def _final_policy_record(final: dict, policy: dict) -> dict:
        status = final["status"]
        if status == "completed":
            status = {
                "auto_merged_low_risk": "completed_merged",
                "auto_merge_requested_low_risk": "completed_merge_requested",
                "hold_for_automated_remediation": "completed_held_for_remediation",
            }.get(str(policy.get("action") or ""), status)
        return {**final, "policy_decision": policy, "status": status}

    def _retort_stop(self, context: _RunContext, employee_id: str) -> Optional[Dict[str, Any]]:
        gate = self.execution.retort_before_review(
            run_id=context.run_id,
            branch=context.branch,
            para_task_id=str(context.para_task_id or ""),
            memory=context.memory,
        )
        if not gate.get("blocked"):
            return None
        scope_only = retort_remediation.retort_scope_only_clarification(gate)
        error = str(gate.get("reason") or "retort_clarification_pending")
        record = {
            "employee_id": employee_id,
            "error": error,
            "ok": False,
            "para": {},
            "phase": "step",
            "report_excerpt": "",
            "run_id": context.run_id,
            "status": "completed_held_for_remediation" if scope_only else "failed",
            "step": "review",
            "timestamp": config._iso(self.now()),
            "retort_clarification": gate,
        }
        context.steps.append(record)
        self.state.append(record)
        policy_override = None
        if scope_only:
            policy_override = {
                "action": "hold_for_automated_remediation",
                "detail": "Retort requires a smaller clean-base patch before unattended review.",
                "reason": retort_remediation.RETORT_SCOPE_REASON,
                "resume_from_clean_baseline": True,
            }
        return self._finish(
            context,
            status="failed",
            extra={
                "error": error,
                "failed_step": "review",
                "retort_clarification": gate,
            },
            policy_override=policy_override,
        )

    def _dispatch_step(
        self,
        context: _RunContext,
        employee_id: str,
        step_name: str,
        task_text: str,
        extra: dict,
    ) -> Dict[str, Any]:
        base_branch = str(extra.get("branch") or "").strip() if step_name == "code" else ""
        extra = {**extra, "request_id": extra.get("request_id") or uuid.uuid4().hex}
        pending = {
            "state": "dispatching",
            "run_id": context.run_id,
            "user_id": context.user_id,
            "employee_id": employee_id,
            "step": step_name,
            "request_id": extra["request_id"],
            "task_id": str(extra.get("para_task_id") or ""),
            "code_task_id": context.para_task_id,
            "branch": context.branch,
            "steps": list(context.steps),
            "scope_steps": context.scope_steps,
        }
        context.memory["pending_execution"] = pending
        self.state.write_memory(context.memory)
        result, ok, failure, para, report, code_retries, marker_retries = self.execution.run_step(
            employee_id=employee_id,
            step_name=step_name,
            task_text=task_text,
            extra=extra,
            user_id=context.user_id,
            run_id=context.run_id,
        )
        identity_mismatch = (
            bool(extra.get("para_task_id")) and para.get("task_id") != extra["para_task_id"]
        )
        if not identity_mismatch and para.get("task_id") and context.para_task_id is None:
            context.para_task_id = str(para["task_id"])
        if not identity_mismatch and step_name == "code" and para.get("branch"):
            context.branch = str(para["branch"])
        uncertain = execution_requires_reconciliation(result)
        if identity_mismatch:
            uncertain = True
            failure = "original_execution_identity_mismatch"
        if uncertain:
            ok = False
            failure = failure or "original_execution_requires_reconciliation"
        validation = None
        if step_name == "code" and ok and base_branch:
            validation = self.execution.validate_branch_delivery(
                base_branch=base_branch, delivered_branch=str(context.branch or "")
            )
            if not validation.get("ok"):
                ok = False
                failure = str(validation.get("reason") or "")
        record = {
            "employee_id": employee_id,
            "error": failure,
            "ok": ok,
            "para": para,
            "phase": "step",
            "report_excerpt": report,
            "retry_attempts": result.get("self_maintenance_retry_attempts"),
            "code_fix_retry_rounds": code_retries,
            "marker_retry_rounds": marker_retries,
            "run_id": context.run_id,
            "status": ("waiting_reconciliation" if uncertain else ("success" if ok else "failed")),
            "requires_reconciliation": uncertain,
            "step": step_name,
            "timestamp": config._iso(self.now()),
        }
        if validation is not None:
            record["branch_delivery_validation"] = validation
        context.steps.append(record)
        self.state.append(record)
        if uncertain:
            pending.update(
                state="waiting_reconciliation",
                task_id=pending["task_id"] or para.get("task_id"),
                code_task_id=context.para_task_id,
                branch=context.branch,
            )
        else:
            pending.update(
                state="settled",
                task_id=para.get("task_id"),
                code_task_id=context.para_task_id,
                branch=context.branch,
                steps=list(context.steps),
            )
        self.state.write_memory(context.memory)
        return record

    def _finish(
        self,
        context: _RunContext,
        *,
        status: str,
        extra: Optional[Dict[str, Any]] = None,
        policy_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        pending = context.memory.get("pending_execution") or {}
        if pending.get("state") in {"finalizing", "finalized", "recording_outcome"}:
            # A final policy can POST a merge or deploy. An exception after its
            # intent is durable is not permission to replay it as a failed run.
            record = {
                "created_at": config._iso(self.now()),
                "phase": "skip",
                "run_id": pending["final_run_id"],
                "status": "waiting_reconciliation",
                "reason": "pending_finalization_requires_reconciliation",
                "triggered_by": context.triggered_by,
                "requires_reconciliation": True,
            }
            self.state.append(record)
            return record
        terminal = pending.get("state") == "settled" and (
            status == "completed" or (context.steps and context.steps[-1].get("ok") is False)
        )
        final = {
            "branch": context.branch,
            "completed_at": config._iso(self.now()),
            "para_task_id": context.para_task_id,
            "phase": "complete",
            "run_id": context.run_id,
            "started_at": config._iso(context.started_at),
            "status": status,
            "steps": context.steps,
            "triggered_by": context.triggered_by,
            **(extra or {}),
        }
        if context.resume_candidate:
            final["resume_candidate"] = context.resume_candidate
        preparation = (
            self.policy.prepare(gate=context.gate, policy_override=policy_override)
            if terminal and self.policy.recover is not None and self.policy.prepare is not None
            else None
        )
        if terminal:
            pending.update(
                state="finalizing",
                final_run_id=context.run_id,
                final_gate=context.gate,
                final_steps=list(context.steps),
                final_record=final,
            )
            if preparation is None:
                self.state.write_memory(context.memory)
            else:
                self._checkpoint_final_policy(context.memory, preparation)
        policy = (
            policy_override
            if policy_override is not None
            else self.policy.decide(
                branch=context.branch,
                gate=context.gate,
                para_task_id=context.para_task_id,
                run_id=context.run_id,
                status=status,
                steps=context.steps,
                **(
                    {"frozen_scope": preparation["policy"]["deployment_scope"]}
                    if preparation is not None
                    else {}
                ),
                **(
                    {
                        "checkpoint": lambda progress: self._checkpoint_final_policy(
                            context.memory, progress
                        )
                    }
                    if terminal and self.policy.recover is not None
                    else {}
                ),
            )
        )
        final = self._final_policy_record(final, policy)
        if terminal:
            pending.update(state="finalized", final_outcome=final)
            self.state.write_memory(context.memory)
            return self._record_final_outcome(context.memory, final)
        self.state.append(final)
        self.state.record_outcome(final, context.gate)
        return final


def run_self_maintenance_loop(
    *,
    triggered_by: str = "manual",
    force: bool = False,
    reason: Optional[str] = None,
    remediation_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run one maintenance transaction with the configured production services."""
    return MaintenanceRuntime().run(
        triggered_by=triggered_by,
        force=force,
        reason=reason,
        remediation_context=remediation_context,
    )
