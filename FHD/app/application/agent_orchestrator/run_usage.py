"""Tool/model charges, compensation and run usage summaries.

This component owns no execution or planner state. Its only mutable inputs are
explicit AgentRun/ToolCall records, so accounting can be exercised independently.
"""

from __future__ import annotations

from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.runtime_dependencies import RuntimeDependencies
from app.utils.operational_errors import RECOVERABLE_ERRORS


class RunUsageLedger:
    def __init__(self, dependencies: RuntimeDependencies) -> None:
        self.dependencies = dependencies

    def record_tool_usage_entry(self, run: AgentRun, tool_call: ToolCall) -> bool:
        if tool_call.cost_units <= 0:
            tool_call.metadata["usage_ledger"] = {"status": "not_required", "cost_units": 0}
            return True
        if isinstance(tool_call.metadata.get("usage_ledger"), dict):
            return True
        try:
            from app.infrastructure.billing.model_usage import record_tool_usage

            entry = record_tool_usage(
                run_id=run.run_id,
                user_id=run.user_id,
                tool_id=tool_call.tool_id,
                action=tool_call.action,
                call_id=tool_call.call_id,
                permission=tool_call.permission,
                status="pre_execution",
                cost_units=tool_call.cost_units,
                source="agent_orchestrator.tool_call",
                usage_key=f"{run.run_id}:{tool_call.call_id}:tool_call",
                metadata={
                    "step_id": tool_call.step_id,
                    "node_id": tool_call.node_id,
                    "attempt_count": tool_call.metadata.get("attempt_count"),
                    "risk": tool_call.metadata.get("risk"),
                    "idempotent": tool_call.metadata.get("idempotent"),
                },
            )
        except RECOVERABLE_ERRORS as exc:
            tool_call.metadata["usage_ledger"] = {"status": "failed", "message": str(exc)}
            run.metadata["tool_usage_ledger_status"] = "failed"
            run.add_event(
                "billing.record_failed",
                "工具调用用量账本写入失败",
                {
                    "call_id": tool_call.call_id,
                    "tool_id": tool_call.tool_id,
                    "action": tool_call.action,
                    "cost_units": tool_call.cost_units,
                    "error": str(exc),
                },
            )
            return True
        tool_call.metadata["usage_ledger"] = {
            "usage_id": entry.get("usage_id"),
            "usage_key": entry.get("usage_key"),
            "entry_type": entry.get("entry_type"),
            "status": "recorded",
        }
        wallet_debit = (
            entry.get("wallet_debit") if isinstance(entry.get("wallet_debit"), dict) else {}
        )
        if wallet_debit:
            tool_call.metadata["wallet_debit"] = wallet_debit
        tool_call.metadata["billing_status"] = entry.get("billing_status")
        tool_call.metadata["billing_source"] = entry.get("billing_source")
        self.refresh_tool_usage_metadata(run, entry)
        event_payload = {
            "usage_id": entry.get("usage_id"),
            "call_id": tool_call.call_id,
            "tool_id": tool_call.tool_id,
            "action": tool_call.action,
            "cost_units": entry.get("cost_units"),
            "billing_status": entry.get("billing_status"),
            "billing_source": entry.get("billing_source"),
            "wallet_debit": wallet_debit,
            "source": "agent_orchestrator.tool_call",
        }
        billing_status = str(entry.get("billing_status") or "")
        wallet_payload: dict[str, Any] = (
            dict(wallet_debit) if isinstance(wallet_debit, dict) else {}
        )
        if billing_status == "debited":
            self.refresh_wallet_balance_metadata(run, wallet_payload)
            run.add_event("billing.debited", "工具调用用量已从 AI 钱包扣减", event_payload)
            return True
        if billing_status == "insufficient_balance":
            self.refresh_wallet_balance_metadata(run, wallet_payload)
            run.status = "failed"
            run.error = "AI tool wallet balance insufficient"
            run.add_event("billing.insufficient_balance", run.error, event_payload)
            return False
        if billing_status == "market_debit_failed":
            run.status = "failed"
            run.error = "AI tool market wallet debit failed"
            run.add_event("billing.debit_failed", run.error, event_payload)
            return False
        run.add_event("billing.recorded", "工具调用用量已写入 AI 账本", event_payload)
        return True

    def record_tool_usage_refund(self, run: AgentRun, tool_call: ToolCall, *, reason: str) -> None:
        usage_ledger = (
            tool_call.metadata.get("usage_ledger")
            if isinstance(tool_call.metadata.get("usage_ledger"), dict)
            else {}
        )
        if not isinstance(usage_ledger, dict):
            usage_ledger = {}
        usage_key = str(usage_ledger.get("usage_key") or "")
        if not usage_key or isinstance(tool_call.metadata.get("wallet_refund"), dict):
            return
        try:
            from app.infrastructure.billing.model_usage import refund_tool_usage

            entry = refund_tool_usage(
                usage_key=usage_key, refund_key=f"{usage_key}:refund", reason=reason
            )
        except RECOVERABLE_ERRORS as exc:
            tool_call.metadata["wallet_refund"] = {"status": "failed", "message": str(exc)}
            run.add_event(
                "billing.refund_failed",
                "工具调用失败补偿记录失败",
                {
                    "call_id": tool_call.call_id,
                    "tool_id": tool_call.tool_id,
                    "action": tool_call.action,
                    "usage_key": usage_key,
                    "error": str(exc),
                },
            )
            return
        refund = entry.get("refund") if isinstance(entry.get("refund"), dict) else {}
        if not refund:
            return
        tool_call.metadata["wallet_refund"] = refund
        self.refresh_tool_refund_metadata(run, refund)
        self.refresh_wallet_balance_metadata(run, refund)
        status = str(refund.get("status") or "")
        event_type = (
            "billing.refunded"
            if status == "refunded"
            else "billing.refund_pending"
            if status == "refund_pending"
            else "billing.refund_recorded"
        )
        run.add_event(
            event_type,
            "工具调用失败已记录补偿",
            {
                "call_id": tool_call.call_id,
                "tool_id": tool_call.tool_id,
                "action": tool_call.action,
                "usage_key": usage_key,
                "refund_status": status,
                "cost_units": refund.get("cost_units"),
                "wallet_refund": refund,
            },
        )

    @staticmethod
    def refresh_wallet_balance_metadata(run: AgentRun, wallet_debit: dict[str, Any]) -> None:
        if "balance_after_units" in wallet_debit:
            run.metadata["model_wallet_balance_units"] = wallet_debit.get("balance_after_units", 0)
            run.metadata["ai_wallet_balance_units"] = wallet_debit.get("balance_after_units", 0)
        if "balance_after_yuan" in wallet_debit:
            run.metadata["model_wallet_balance_yuan"] = wallet_debit.get("balance_after_yuan")
            run.metadata["ai_wallet_balance_yuan"] = wallet_debit.get("balance_after_yuan")

    @staticmethod
    def refresh_tool_usage_metadata(run: AgentRun, entry: dict[str, Any]) -> None:
        run.metadata["tool_usage_entry_count"] = (
            int(run.metadata.get("tool_usage_entry_count") or 0) + 1
        )
        run.metadata["tool_usage_cost_units_total"] = int(
            run.metadata.get("tool_usage_cost_units_total") or 0
        ) + int(entry.get("cost_units") or 0)
        run.metadata["tool_usage_ledger_status"] = "recorded"

    @staticmethod
    def refresh_tool_refund_metadata(run: AgentRun, refund: dict[str, Any]) -> None:
        run.metadata["tool_usage_refund_count"] = (
            int(run.metadata.get("tool_usage_refund_count") or 0) + 1
        )
        if str(refund.get("status") or "") == "refunded":
            run.metadata["tool_usage_refund_cost_units_total"] = int(
                run.metadata.get("tool_usage_refund_cost_units_total") or 0
            ) + int(refund.get("cost_units") or 0)
        run.metadata["tool_usage_refund_status"] = str(refund.get("status") or "")

    @staticmethod
    def cost_units_total(run: AgentRun) -> int:
        return sum(int(call.cost_units or 0) for call in run.tool_calls)

    def step_cost_units(self, step: AgentStep) -> int:
        spec = self.dependencies.action_spec(step.tool_id, step.action)
        try:
            return int(getattr(spec, "cost_units", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def refresh_run_cost_metadata(self, run: AgentRun) -> None:
        run.metadata["tool_call_count"] = len(run.tool_calls)
        run.metadata["cost_units_total"] = self.cost_units_total(run)
        run.metadata["ai_cost_units_total"] = int(run.metadata["cost_units_total"]) + int(
            run.metadata.get("llm_cost_units_total") or 0
        )
        self.dependencies.refresh_budget(run)

    @staticmethod
    def refresh_model_usage_metadata(run: AgentRun, entry: dict[str, Any]) -> None:
        run.metadata["model_usage_entry_count"] = (
            int(run.metadata.get("model_usage_entry_count") or 0) + 1
        )
        run.metadata["model_usage_cost_units_total"] = int(
            run.metadata.get("model_usage_cost_units_total") or 0
        ) + int(entry.get("cost_units") or 0)
        run.metadata["model_usage_ledger_status"] = "recorded"

    def refresh_llm_metadata(self, run: AgentRun) -> None:
        from app.application.agent_orchestrator.trace_model_usage import (
            refresh_llm_receipt_metadata,
        )

        refresh_llm_receipt_metadata(run)
        self.refresh_run_cost_metadata(run)

    @staticmethod
    def append_llm_summary_to_final_output(run: AgentRun) -> None:
        final_output = dict(run.final_output or {})
        if run.llm_calls:
            final_output["llm_calls"] = [call.to_dict() for call in run.llm_calls]
            final_output["llm_token_total"] = run.metadata.get("llm_token_total", 0)
            final_output["llm_cost_units_total"] = run.metadata.get("llm_cost_units_total", 0)
        if "tool_usage_entry_count" in run.metadata:
            final_output["tool_usage_entry_count"] = run.metadata.get("tool_usage_entry_count", 0)
            final_output["tool_usage_cost_units_total"] = run.metadata.get(
                "tool_usage_cost_units_total", 0
            )
            final_output["tool_usage_ledger_status"] = run.metadata.get(
                "tool_usage_ledger_status", ""
            )
        if "tool_usage_refund_count" in run.metadata:
            final_output["tool_usage_refund_count"] = run.metadata.get("tool_usage_refund_count", 0)
            final_output["tool_usage_refund_cost_units_total"] = run.metadata.get(
                "tool_usage_refund_cost_units_total", 0
            )
            final_output["tool_usage_refund_status"] = run.metadata.get(
                "tool_usage_refund_status", ""
            )
        final_output["ai_cost_units_total"] = run.metadata.get("ai_cost_units_total", 0)
        run.final_output = final_output

    @staticmethod
    def refresh_repair_metadata(run: AgentRun) -> None:
        run.metadata["observation_count"] = sum(len(step.observations) for step in run.steps)
        run.metadata["repair_count"] = sum(len(step.repair_history) for step in run.steps)
