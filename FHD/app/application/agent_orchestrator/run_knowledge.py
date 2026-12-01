"""Persist formal task outcomes on the existing run ledger."""

from __future__ import annotations

import copy
import logging

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES, SUCCEEDED_STATES
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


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
            from app.application.agent_orchestrator.task_context import task_context_of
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
            ctx = dict(run.metadata.get("runtime_context") or {})
            task = task_context_of(run)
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
