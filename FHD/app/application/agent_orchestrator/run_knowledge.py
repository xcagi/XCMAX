"""Persist formal task outcomes on the existing run ledger."""

from __future__ import annotations

import copy
import logging
from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
DISPATCH_PROTOCOL = "xcagi.employee-dispatch.v1"


def build_employee_dispatch_decision(
    run: AgentRun,
    *,
    employee_id: str,
    capability_versions: Mapping[str, str],
    selection: Mapping[str, Any] | None = None,
    policy_version: str = "capability_dispatch.v1",
    contract_digest: str = "",
) -> dict[str, Any]:
    """Construct an identity-bound receipt; this does not authorize reassignment."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    context = run.metadata.get("runtime_context") or {}
    versions = dict(capability_versions)
    if (
        not employee_id
        or context.get("employee_id") != employee_id
        or not run.user_id
        or not versions
        or any(
            type(k) is not str or not k or type(v) is not str or not v for k, v in versions.items()
        )
        or not policy_version
    ):
        raise ValueError(
            "dispatch evidence requires an authorized employee and versioned capabilities"
        )
    decision = {
        "protocol": DISPATCH_PROTOCOL,
        "run_id": run.run_id,
        "task_id": str(task_context_of(run).get("task_id") or run.run_id),
        "user_id": run.user_id,
        "tenant_id": tenant_id_of_run(run),
        "mod_id": mod_id_of_run(run),
        "employee_id": employee_id,
        "capability_ids": sorted(versions),
        "capability_versions": versions,
        "policy_version": policy_version,
        "contract_digest": contract_digest,
        "selection": copy.deepcopy(dict(selection or {})),
    }
    decision["decision_sha256"] = canonical_hash(decision)
    return decision


def bind_employee_dispatch(
    run: AgentRun,
    *,
    employee_id: str,
    capability_versions: Mapping[str, str],
    selection: Mapping[str, Any] | None = None,
    policy_version: str = "capability_dispatch.v1",
    contract_digest: str = "",
) -> dict[str, Any]:
    """Freeze the host's authorized choice before the first execution, once."""
    decision = build_employee_dispatch_decision(
        run,
        employee_id=employee_id,
        capability_versions=capability_versions,
        selection=selection,
        policy_version=policy_version,
        contract_digest=contract_digest,
    )
    previous = run.metadata.get("dispatch_decision")
    if previous is not None:
        if previous != decision:
            raise ValueError("the original employee dispatch decision cannot change")
        return copy.deepcopy(decision)
    if run.status not in {"queued", "planning"} or run.tool_calls or run.llm_calls:
        raise ValueError("dispatch decisions cannot be manufactured after execution")
    run.metadata["dispatch_decision"] = copy.deepcopy(decision)
    run.add_event(
        "dispatch.bound", "已绑定授权员工与原派工合同", {"decision": copy.deepcopy(decision)}
    )
    return copy.deepcopy(decision)


def _valid_dispatch_decision(run: AgentRun) -> dict[str, Any] | None:
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    decision = run.metadata.get("dispatch_decision")
    if not isinstance(decision, dict) or decision.get("protocol") != DISPATCH_PROTOCOL:
        return None
    context = run.metadata.get("runtime_context") or {}
    versions = decision.get("capability_versions")
    if (
        not isinstance(versions, dict)
        or not versions
        or any(
            type(k) is not str or not k or type(v) is not str or not v for k, v in versions.items()
        )
        or decision.get("capability_ids") != sorted(versions)
        or not context.get("employee_id")
        or decision.get("employee_id") != context.get("employee_id")
        or decision.get("run_id") != run.run_id
        or decision.get("task_id") != str(task_context_of(run).get("task_id") or run.run_id)
        or decision.get("user_id") != run.user_id
        or decision.get("tenant_id") != tenant_id_of_run(run)
        or decision.get("mod_id") != mod_id_of_run(run)
        or not decision.get("policy_version")
    ):
        return None
    try:
        if decision.get("decision_sha256") != canonical_hash(
            {key: value for key, value in decision.items() if key != "decision_sha256"}
        ):
            return None
        if decision.get("contract_digest") and decision["contract_digest"] != canonical_hash(
            run.metadata.get("dispatch_contract")
        ):
            return None
    except (TypeError, ValueError):
        return None
    if not any(
        event.event_type == "dispatch.bound" and event.data.get("decision") == decision
        for event in run.events
    ):
        return None
    return decision


def _dispatch_outcome(run: AgentRun) -> bool | None:
    """Positive and negative labels both need an independent, bound readback."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.result_verification import (
        _binding_valid,
        latest_step_call,
        summarize_verification,
        verified_effect_receipt,
    )
    from app.application.agent_orchestrator.verification_cognition import dispatch_pending_receipt
    from app.domain.task_lifecycle.results import (
        execution_result_error,
        execution_result_outcome_unknown,
        execution_result_pending_state,
    )

    if (
        run.status not in {"completed", "failed"}
        or execution_result_pending_state(run.final_output)
        or any(
            execution_result_outcome_unknown(output, include_execution=True)
            for output in [run.final_output, *(call.output for call in run.tool_calls)]
        )
    ):
        return None
    for call in run.tool_calls:
        if not execution_result_pending_state(call.output):
            continue
        step = next((row for row in run.steps if row.step_id == call.step_id), None)
        receipt = call.output.get("_dispatch_pending_receipt") or {}
        verdict = call.metadata.get("verification")
        checks = verdict.get("checks") if isinstance(verdict, dict) else None
        if not isinstance(checks, list) or any(
            not isinstance(check, dict) or not isinstance(check.get("evidence", {}), dict)
            for check in checks
        ):
            return None
        if (
            step is None
            or latest_step_call(run, step) is not call
            or not dispatch_pending_receipt(call.output, step=step)
            or (receipt.get("run_id"), receipt.get("call_id")) != (run.run_id, call.call_id)
            or not verified_effect_receipt(run, step)
            or not any(
                check.get("source") == "original_employee_sdk_run"
                and check.get("status") == "passed"
                and (check.get("evidence") or {}).get("run_id") == receipt.get("child_run_id")
                and check["evidence"].get("parent_run_id") == run.run_id
                and check["evidence"].get("goal_sha256")
                and check["evidence"].get("report_sha256")
                for check in checks
            )
        ):
            return None
    report = summarize_verification(run)
    if run.status == "completed":
        return (
            True
            if report.get("accepted") is True
            and report.get("independently_verified_steps", 0) > 0
            and not execution_result_error(run.final_output)
            else None
        )
    for step in run.steps:
        failed_call = latest_step_call(run, step)
        if failed_call is None:
            continue
        verdict = failed_call.metadata.get("verification") or {}
        contract = failed_call.metadata.get("verification_contract") or {}
        try:
            if (
                verdict.get("status") == "failed"
                and verdict.get("accepted") is False
                and _binding_valid(
                    run, step, failed_call, run.metadata.get("runtime_context") or {}, contract
                )
                and verdict.get("contract_sha256") == contract.get("contract_sha256")
                and verdict.get("output_sha256") == canonical_hash(failed_call.output)
                and verdict.get("evidence_sha256") == canonical_hash(verdict.get("checks"))
                and verdict.get("report_sha256")
                == canonical_hash(
                    {key: value for key, value in verdict.items() if key != "report_sha256"}
                )
                and any(
                    check.get("status") == "failed"
                    and check.get("source")
                    and check.get("evidence")
                    for check in verdict.get("checks", [])
                    if isinstance(check, dict)
                )
            ):
                return False
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return None


def employee_execution_metrics(
    run: AgentRun, repository: AgentRunRepository | None = None
) -> dict[str, Any]:
    """Read original charges once; SDK active time is not a delivery wall-clock SLA."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.dispatch_budget_projection import budget_children
    from app.application.agent_orchestrator.dispatch_resources import dispatch_parent_binding
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled

    tool_calls = list({call.call_id: call for call in run.tool_calls}.values())
    llm_calls = list({call.call_id: call for call in run.llm_calls}.values())

    def total(values):
        return (
            float(sum(values))
            if values and all(type(v) in (int, float) and isfinite(v) and v >= 0 for v in values)
            else None
        )

    metrics = {
        "cost_units": total([call.cost_units for call in tool_calls + llm_calls]),
        "duration_ms": total(
            [call.duration_ms for call in tool_calls] + [call.latency_ms for call in llm_calls]
        ),
    }
    unknown = {"cost_units": None, "duration_ms": None}
    try:
        children = budget_children(run)
    except (AttributeError, KeyError, TypeError):
        return unknown
    if not children:
        return metrics
    if repository is None or len(children) > 16 or _dispatch_outcome(run) is not True:
        return unknown
    sources = []
    for child_id in children:
        child = repository.get(child_id)
        if (
            child is None
            or child.status != "completed"
            or child.metadata.get("runtime_type") != "xiaox"
            or any(
                not isinstance(child.metadata.get(key), dict)
                for key in (
                    "runtime_context",
                    "dispatch_contract",
                    "parent_budget_reservation",
                    "xiaox_runtime",
                )
            )
            or not isinstance(child.final_output.get("xiaox_result"), dict)
            or _valid_dispatch_decision(child) is None
            or dispatch_parent_binding(run, child) != "assignment"
        ):
            return unknown
        marker = child.metadata.get("parent_budget_reservation") or {}
        runtime = child.metadata.get("xiaox_runtime") or {}
        calls = runtime.get("calls", {})
        models = runtime.get("model_requests", {})
        if (
            not isinstance(calls, dict)
            or not isinstance(models, dict)
            or any(
                not isinstance(row, dict) or not isinstance(row.get("state"), str)
                for row in models.values()
            )
        ):
            return unknown
        distinct: dict[str, dict[str, Any]] = {}
        for call in calls.values():
            if (
                not isinstance(call, dict)
                or not isinstance(call.get("child_task_id"), str)
                or not call["child_task_id"]
                or not isinstance(call.get("child_run_id"), str)
                or not call["child_run_id"]
                or call.get("reservation_state") != "settled"
                or call.get("reservation_units") != 0
                or type(call.get("accounted_cost_units")) is not int
                or call["accounted_cost_units"] < 0
                or (call["child_task_id"] in distinct and distinct[call["child_task_id"]] != call)
            ):
                return unknown
            distinct[call["child_task_id"]] = call
        # Runtime ToolCalls are projections of those same original registered
        # calls. Their charges are already in accounted_cost_units, once.
        if any(
            call.metadata.get("source") != "xiaox_child_receipt"
            or not isinstance(call.metadata.get("child_run_id"), str)
            or call.metadata.get("child_run_id")
            not in {row.get("child_run_id") for row in distinct.values()}
            or not call.metadata.get("child_call_id")
            for call in child.tool_calls
        ):
            return unknown
        actual = total(
            [call.cost_units for call in {row.call_id: row for row in child.llm_calls}.values()]
            + [call["accounted_cost_units"] for call in distinct.values()]
        )
        if (
            marker.get("state") != "settled"
            or marker.get("remaining_units") != 0
            or actual is None
            or type(marker.get("accounted_units")) is not int
            or marker["accounted_units"] != actual
            or child.metadata.get("ai_cost_units_total") != actual
            or model_unsettled(runtime)
        ):
            return unknown
        metrics["cost_units"] = (
            metrics["cost_units"] + actual if metrics["cost_units"] is not None else None
        )
        seconds = runtime.get("active_seconds")
        duration = (
            seconds * 1000
            if isinstance(seconds, (int, float))
            and type(seconds) in (int, float)
            and isfinite(seconds)
            and seconds >= 0
            and runtime.get("runtime_status") == "completed"
            and runtime.get("revoked") is True
            and runtime.get("closed_at")
            and not runtime.get("active_started_at")
            and not runtime.get("coordinator_active")
            and (child.final_output.get("xiaox_result") or {}).get("active_seconds") == seconds
            else None
        )
        metrics["duration_ms"] = (
            metrics["duration_ms"] + duration
            if metrics["duration_ms"] is not None and duration is not None
            else None
        )
        sources.append(
            {
                "run_id": child.run_id,
                "decision": child.metadata["dispatch_decision"],
                "settlement": marker,
                "calls": calls,
                "tool_calls": [call.to_dict() for call in child.tool_calls],
                "llm_calls": [call.to_dict() for call in child.llm_calls],
                "active_seconds": seconds,
                "goal_report": child.metadata.get("runtime_goal_verification"),
            }
        )
    if metrics["cost_units"] != run.metadata.get("ai_cost_units_total"):
        return unknown
    return {**metrics, "metric_sources_sha256": canonical_hash(sources)}


def employee_performance(
    repository: AgentRunRepository,
    *,
    user_id: str,
    tenant_id: str,
    mod_id: str = "",
    candidate_ids: set[str],
    capability_ids: Sequence[str] = (),
    capability_versions: Mapping[str, Mapping[str, str]] | None = None,
    limit: int = 200,
) -> dict[str, dict[str, Any]]:
    """Derive scoped employee quality from SQL receipts; never store scores or grant rights.

    ``capability_versions`` is keyed by employee ID, then capability ID. Omitted
    expectations select the newest observed version per employee and do not mix
    older versions. Duration is summed recorded call time, not wall-clock SLA.
    Every page is filtered by authorization scope in SQL before its hard limit.
    """
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    if not user_id or not candidate_ids:
        return {}
    bound = max(1, min(1000, int(limit)))
    result: dict[str, dict[str, Any]] = {
        employee: {
            "verified_successes": 0,
            "verified_failures": 0,
            "unknown": 0,
            "sample_size": 0,
            "quality": 0.5,
            "recent_quality": None,
            "historical_quality": None,
            "degraded": False,
            "cost_units": None,
            "duration_ms": None,
            "evidence_run_ids": [],
            "capability_versions": {},
        }
        for employee in sorted(candidate_ids)
    }
    labels: dict[str, list[bool]] = {employee: [] for employee in result}
    costs: dict[str, list[float]] = {employee: [] for employee in result}
    durations: dict[str, list[float]] = {employee: [] for employee in result}
    expected = {
        employee: dict(versions) for employee, versions in (capability_versions or {}).items()
    }
    seen: set[str] = set()
    before = None
    scanned = 0
    while scanned < bound:
        page_size = min(100, bound - scanned)
        rows = repository.list_dispatch_history(
            user_id=user_id,
            tenant_id=tenant_id,
            mod_id=mod_id,
            employee_ids=candidate_ids,
            limit=page_size,
            before=before,
        )
        if not rows:
            break
        scanned += len(rows)
        for run in rows:
            if run.run_id in seen:
                continue
            seen.add(run.run_id)
            if (run.user_id, tenant_id_of_run(run), mod_id_of_run(run)) != (
                user_id,
                tenant_id,
                mod_id,
            ):
                continue
            decision = _valid_dispatch_decision(run)
            employee = (run.metadata.get("runtime_context") or {}).get("employee_id")
            if employee not in result:
                continue
            row = result[employee]
            if decision is None or run.metadata.get("dispatch_history"):
                row["unknown"] += 1
                continue
            versions = decision["capability_versions"]
            if any(key not in versions for key in capability_ids):
                continue
            expected.setdefault(
                employee, {key: versions[key] for key in capability_ids or versions}
            )
            if any(versions.get(key) != version for key, version in expected[employee].items()):
                continue
            row["capability_versions"] = dict(expected[employee])
            outcome = _dispatch_outcome(run)
            if outcome is None:
                row["unknown"] += 1
                continue
            labels[employee].append(outcome)
            row["verified_successes" if outcome else "verified_failures"] += 1
            row["evidence_run_ids"].append(run.run_id)
            metrics = employee_execution_metrics(run, repository)
            for key, totals in (("cost_units", costs), ("duration_ms", durations)):
                if metrics[key] is not None:
                    totals[employee].append(metrics[key])
        cursor = (rows[-1].updated_at, rows[-1].run_id)
        if len(rows) < page_size or (before is not None and cursor >= before):
            break
        before = cursor
    for employee, row in result.items():
        outcomes = labels[employee]
        count = len(outcomes)
        row.update(
            sample_size=count,
            quality=(sum(outcomes) + 1) / (count + 2),
            scanned=scanned,
            window_limited=scanned >= bound,
        )
        if count >= 10:
            recent = sum(outcomes[:5]) / 5
            historical = sum(outcomes[5:]) / len(outcomes[5:])
            row.update(
                recent_quality=recent,
                historical_quality=historical,
                degraded=historical - recent >= 0.25,
            )
        for key, values in (("cost_units", costs[employee]), ("duration_ms", durations[employee])):
            row[key] = sum(values) / len(values) if values else None
    return result


class RunKnowledge:
    def __init__(self, repository: AgentRunRepository) -> None:
        self.repository = repository

    def remember_run_outcome_for(self, run: AgentRun) -> None:
        """Write accepted results back through the existing memory namespace."""
        try:
            from app.application.agent_orchestrator.business_action_ledger import canonical_hash
            from app.application.agent_orchestrator.result_verification import (
                summarize_verification,
            )
            from app.application.agent_orchestrator.task_context import task_context_of
            from app.application.agent_runtime.pipeline import (
                agent_runtime_hooks_enabled,
                remember_run_outcome,
            )
            from app.domain.task_lifecycle.results import execution_result_error

            if not agent_runtime_hooks_enabled():
                return
            report = summarize_verification(run)
            completed = run.status == "completed"
            reason = (
                "execution_not_terminal"
                if run.status not in {"completed", "failed", "cancelled", "rejected"}
                else "result_not_verified"
                if completed
                and (report.get("accepted") is not True or execution_result_error(run.final_output))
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
