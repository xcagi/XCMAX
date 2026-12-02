"""Persist formal task outcomes on the existing run ledger."""

from __future__ import annotations

import copy
import logging
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES, SUCCEEDED_STATES
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def complexity_outcome_projection(run: AgentRun) -> dict[str, Any]:
    """Project original, independently verified SQL evidence; never invent labels.

    This function performs no I/O and is safe inside the existing run CAS. A
    successful business outcome does not prove a complexity label was correct.
    """
    from app.application.agent_runtime.goal_verification_task import _identity
    from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
    from app.domain.task_lifecycle.agent_runtime_contract import (
        canonical_digest,
        goal_answers,
        goal_report_coverage,
        validate_runtime_goal,
    )
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
    from app.domain.task_lifecycle.task_complexity import TASK_COMPLEXITY_PROTOCOL

    blocked = {"status": "blocked", "reason": "independent_evidence_unavailable"}
    try:
        assessment = run.metadata.get("task_complexity")
        if (
            run.status != "completed"
            or not isinstance(assessment, dict)
            or assessment.get("protocol") != TASK_COMPLEXITY_PROTOCOL
            or assessment.get("status") != "assessed"
            or assessment.get("level") not in {"C0", "C1", "C2", "C3", "C4", "C5"}
            or assessment.get("run_id") != run.run_id
            or assessment.get("goal_digest") != validate_runtime_goal(run)
            or not assessment.get("assessment_id")
            or not assessment.get("policy_version")
        ):
            return blocked
        history = [
            event.data.get("assessment")
            for event in run.events
            if event.event_type == "runtime.complexity.assessed"
        ]
        if not history or history[-1] != assessment:
            return {**blocked, "reason": "classification_event_mismatch"}
        runtime = run.metadata.get("xiaox_runtime") or {}
        job = run.metadata.get(JOB_KEY) or {}
        review = run.metadata.get("runtime_goal_verification") or {}
        calls = runtime.get("calls") or {}
        rows = [{"call_id": key, **call} for key, call in calls.items()]
        coverage = goal_report_coverage(
            run.metadata["runtime_goal_contract"],
            rows,
            job.get("output", ""),
            goal_answers(run),
            review,
        )
        if (
            model_unsettled(runtime)
            or job.get("state") != "verified"
            or not job.get("job_id")
            or not job.get("input_digest")
            or job.get("input_digest")
            != _identity(run, rows, job.get("output", ""))["input_digest"]
            or job.get("report_digest") != review.get("report_digest")
            or review.get("verifier_version") != VERIFIER_VERSION
            or any(
                job.get(key) != review.get(key)
                for key in ("goal_digest", "evidence_digest", "response_digest")
            )
            or not coverage["completed"]
        ):
            return blocked
        model_rows = [
            row
            for row in (runtime.get("model_requests") or {}).values()
            if row.get("state") == "completed"
            and row.get("purpose") == "verification"
            and row.get("verification_job_id") == job["job_id"]
            and row.get("verification_input_digest") == job["input_digest"]
            and row.get("verification_version") == VERIFIER_VERSION
            and isinstance(row.get("verification_response"), dict)
            and row.get("verification_response_digest")
            == canonical_digest(row["verification_response"])
        ]
        if not model_rows:
            return {**blocked, "reason": "settled_verifier_request_unavailable"}
        sample_id = canonical_digest(
            [run.run_id, assessment["assessment_id"], review["report_digest"]]
        )
        return {
            "status": "observed",
            "sample_id": sample_id,
            "run_id": run.run_id,
            "goal_digest": assessment["goal_digest"],
            "assessment_id": assessment["assessment_id"],
            "assessment_digest": canonical_digest(assessment),
            "policy_version": assessment["policy_version"],
            "level": assessment.get("level"),
            "strategy": assessment.get("strategy"),
            "goal_success": True,
            "business_success": True if coverage["mode"] == "business" else None,
            "verification_mode": coverage["mode"],
            "classification_verdict": "unlabelled",
            "verification_report_digest": review["report_digest"],
            "model_receipt_digest": canonical_digest(model_rows),
            "business_receipt_digest": canonical_digest(rows),
            "reassessments": len(history) - 1,
            "classification_sequence": [
                row.get("level") for row in history if isinstance(row, dict)
            ],
            "online_label_update": False,
        }
    except (TypeError, ValueError, KeyError, AttributeError):
        return blocked


class RunKnowledge:
    def __init__(self, repository: AgentRunRepository) -> None:
        self.repository = repository

    def remember_run_outcome_for(self, run: AgentRun) -> None:
        """Write accepted results back through the existing memory namespace."""
        # Learning has its own durable acknowledgement. It remains active when
        # the optional memory/RAG projection is disabled or unavailable.
        try:
            from app.application.neuro_learning import record_verified_run_feedback

            record_verified_run_feedback(run_id=run.run_id, user_id=run.user_id)
        except RECOVERABLE_ERRORS as exc:
            logger.warning("verified learning feedback deferred: %s", type(exc).__name__)
        self.observe_complexity_outcome_for(run)
        try:
            # Uncertain adopted effects must withdraw advice even when they are
            # ineligible for success memory. Only committed SQL facts are used.
            self._propose_recovery_learning(run)
            from app.application.agent_orchestrator.business_action_ledger import canonical_hash
            from app.application.agent_orchestrator.redecomposition import (
                recovery_learning_metadata,
            )
            from app.application.agent_orchestrator.result_verification import (
                summarize_verification,
            )
            from app.application.agent_runtime.pipeline import (
                agent_runtime_hooks_enabled,
                remember_run_outcome,
            )
            from app.domain.task_lifecycle.results import (
                execution_result_error,
                verification_supports_business_completion,
            )

            report = summarize_verification(run)
            completed = run.status in SUCCEEDED_STATES
            reason = (
                "execution_not_terminal"
                if run.status not in AGENT_TERMINAL_STATES
                else "result_not_verified"
                if run.status == "timed_out"
                or (
                    completed
                    and (
                        not verification_supports_business_completion(report)
                        or execution_result_error(run.final_output)
                    )
                )
                else ""
            )
            if reason:
                run.add_event(
                    "runtime.memory_writeback",
                    "结果未完成或未通过核验，未写入成功记忆",
                    {"remembered": False, "status": str(run.status), "reason": reason},
                )
                return
            committed = self.repository.get(run.run_id)
            if (
                committed is None
                or committed.user_id != run.user_id
                or committed.status != run.status
                or canonical_hash(committed.final_output) != canonical_hash(run.final_output)
                or canonical_hash(committed.metadata.get("plan_revision"))
                != canonical_hash(run.metadata.get("plan_revision"))
                or (
                    completed
                    and canonical_hash(summarize_verification(committed)) != canonical_hash(report)
                )
            ):
                run.add_event(
                    "runtime.memory_writeback",
                    "终态回执尚未持久化，未写入结果记忆",
                    {
                        "remembered": False,
                        "status": str(run.status),
                        "reason": "terminal_receipt_not_committed",
                    },
                )
                return
            from app.application.agent_orchestrator.plan_selection_feedback import (
                propose_selection_learning,
            )

            propose_selection_learning(self.repository, run)
            if not agent_runtime_hooks_enabled():
                return
            task = committed.metadata.get("task_context")
            identity_fields = ("task_id", "root_run_id")
            task_valid = isinstance(task, dict) and all(
                isinstance(task.get(key), str) and task[key].strip() for key in identity_fields
            )
            current_task = run.metadata.get("task_context")
            if (
                not isinstance(task, dict)
                or not task_valid
                or not isinstance(current_task, dict)
                or any(current_task.get(key) != task[key] for key in identity_fields)
            ):
                run.add_event(
                    "runtime.memory_writeback",
                    "原任务身份未核对通过，未写入结果记忆",
                    {
                        "remembered": False,
                        "status": str(run.status),
                        "reason": "source_task_identity_unavailable"
                        if not task_valid
                        else "source_task_identity_changed",
                    },
                )
                return
            ctx = dict(committed.metadata.get("runtime_context") or {})
            summary = (
                self.run_outcome_summary(run) if completed else str(run.error or run.status)[:600]
            )
            evidence = canonical_hash(
                [
                    {
                        key: row.get(key)
                        for key in (
                            "call_id",
                            "status",
                            "contract_sha256",
                            "output_sha256",
                            "evidence_sha256",
                        )
                    }
                    for row in report["steps"]
                ]
            )
            feedback_id = canonical_hash([run.run_id, run.status, summary, evidence])
            previous = run.metadata.get("memory_feedback") or {}
            if previous.get("feedback_id") == feedback_id and previous.get("remembered") is True:
                return
            metadata = {
                "run_id": run.run_id,
                "task_id": str(task["task_id"]),
                "root_run_id": str(task["root_run_id"]),
                "turn_id": str(task.get("turn_id") or ctx.get("turn_id") or ""),
                "tenant_id": str(ctx.get("tenant_id") or ""),
                "intent": run.intent,
                "status": str(run.status),
                "verification_status": report["status"],
                "evidence_sha256": evidence,
                "feedback_id": feedback_id,
                **recovery_learning_metadata(run),
            }
            remembered = remember_run_outcome(
                user_id=run.user_id,
                task=run.message,
                summary=summary,
                success=completed,
                session_id=str(ctx.get("session_id") or ctx.get("conversation_id") or ""),
                metadata=metadata,
            )
            run.metadata["memory_feedback"] = {**metadata, "remembered": bool(remembered)}
            run.add_event(
                "runtime.memory_writeback",
                "run 终态记忆回写完成" if remembered else "run 终态记忆回写跳过",
                {**metadata, "remembered": bool(remembered)},
            )
        except RECOVERABLE_ERRORS:
            logger.debug("memory writeback hook skipped", exc_info=True)

    def observe_complexity_outcome_for(self, run: AgentRun) -> dict[str, Any]:
        """Export a derived observation after commit; the run remains the fact source.

        The caller persists the feedback marker with its original run CAS. A
        lost export acknowledgement may repeat this observational log row; its
        stable sample_id permits deduplication and no training reward is emitted.
        """
        from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

        if not run.metadata.get("task_complexity"):
            return {"status": "not_applicable"}
        try:
            committed = self.repository.get(run.run_id)
            projection = complexity_outcome_projection(committed) if committed else {}
            if (
                committed is None
                or canonical_digest(committed.final_output) != canonical_digest(run.final_output)
                or projection.get("status") != "observed"
                or projection != complexity_outcome_projection(run)
            ):
                return {"status": "blocked", "reason": "terminal_receipt_not_committed"}
            previous = run.metadata.get("task_complexity_feedback") or {}
            if (
                previous.get("sample_id") == projection["sample_id"]
                and previous.get("exported") is True
            ):
                return previous
            from app.neuro_bus.routing.routing_log import append_routing_decision

            append_routing_decision(
                trace_id=projection["sample_id"],
                features=[],
                action="conscious",
                latency_ms=0.0,
                outcome="complexity_observed",
                reward=None,
                sla_hit=None,
                success=None,
                extra={"source": "task_complexity", "training_eligible": False, **projection},
            )
            feedback = {**projection, "exported": True}
            run.metadata["task_complexity_feedback"] = feedback
            run.add_event(
                "runtime.complexity.feedback",
                "原复杂度决策已关联独立核验结果",
                {
                    "sample_id": projection["sample_id"],
                    "evidence_digest": canonical_digest(projection),
                },
            )
            return feedback
        except RECOVERABLE_ERRORS:
            logger.debug("complexity observation export unavailable", exc_info=True)
            return {"status": "blocked", "reason": "observation_export_unavailable"}

    def _propose_recovery_learning(self, run: AgentRun) -> None:
        """Observe original evidence and queue the existing NeuroBus proposal."""
        from app.application.agent_orchestrator.recovery_learning import (
            observe_recovery_learning,
        )
        from app.application.agent_orchestrator.redecomposition import (
            RedecompositionBlocked,
            recovery_learning_candidate,
        )
        from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository

        try:
            committed = self.repository.get(run.run_id)
            if committed is None or committed.user_id != run.user_id:
                raise RedecompositionBlocked(
                    "recovery_source_uncommitted", "恢复来源不属于原 SQL 任务"
                )
            # A claimed worker may save only its own run. Cross-task advice is
            # reconciled by the existing dispatcher after it settles this claim.
            if not isinstance(self.repository, ClaimedRunRepository):
                observe_recovery_learning(self.repository, committed)
            committed = self.repository.get(run.run_id)
            if committed is None:
                return
            # The observer's original SQL CAS may have appended qualification or
            # withdrawal. A later memory save must preserve that durable winner.
            run.metadata["recovery_learning"] = {
                **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
                **copy.deepcopy(committed.metadata.get("recovery_learning") or {}),
            }
            committed_ids = {event.event_id for event in committed.events}
            run.events = [
                *copy.deepcopy(committed.events),
                *(event for event in run.events if event.event_id not in committed_ids),
            ]
            candidate = recovery_learning_candidate(committed)
        except RedecompositionBlocked as exc:
            run.metadata["recovery_learning"] = {
                **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
                "acceptance": "BLOCKED",
                "blocked_reason": exc.code,
                "automatically_applied": False,
            }
            return
        if not candidate:
            return
        previous = run.metadata.get("recovery_learning") or {}
        if previous.get("candidate_id") == candidate["candidate_id"] and previous.get("queued"):
            return
        from app.mod_sdk.neuro_bus_runtime import publish_neuro_event_runtime

        try:
            queued = publish_neuro_event_runtime(
                "evolution.reflect",
                {
                    "action": "propose",
                    "target": "prompt_template",
                    "critique": "原 SQL 局部恢复结果需要独立留出复验，尚未证明策略改进",
                    "proposal": candidate,
                    "evidence": candidate["source"],
                },
                "ai_service",
            )
        except RECOVERABLE_ERRORS:
            queued = False
            logger.debug("recovery candidate observation remains pending", exc_info=True)
        # A queue ACK proves candidate intake only; never training or promotion.
        run.metadata["recovery_learning"] = {
            **copy.deepcopy(run.metadata.get("recovery_learning") or {}),
            **candidate,
            "queued": bool(queued),
            "delivery_status": "queued" if queued else "neurobus_unavailable",
        }

    @staticmethod
    def run_outcome_summary(run: AgentRun) -> str:
        """终态摘要：优先取工具输出的可读字段，退化为错误/状态描述。"""
        outputs = (
            run.final_output.get("node_outputs") if isinstance(run.final_output, dict) else None
        )
        if isinstance(outputs, dict):
            for value in outputs.values():
                if isinstance(value, dict):
                    for key in ("summary", "message", "output", "result", "preview"):
                        text = str(value.get(key) or "").strip()
                        if text:
                            return text[:600]
                elif isinstance(value, str) and value.strip():
                    return value.strip()[:600]
        return str(run.error or run.status or "")[:600]
