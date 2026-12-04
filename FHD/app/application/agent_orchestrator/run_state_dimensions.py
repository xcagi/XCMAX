"""Independent phase facts projected from the existing, durable run evidence.

``status`` still owns lifecycle scheduling. These public fields do not authorize
execution, approval, replay or delivery; no caller-supplied phase value is trusted.
In particular, an executor receipt is not an independent business verification,
and a publishable result is not a delivery acknowledgement.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers
from app.domain.task_lifecycle.results import (
    STATE_DIMENSION_FIELDS as STATE_DIMENSION_FIELDS,
)
from app.domain.task_lifecycle.results import (
    STATE_DIMENSION_PROTOCOL,
    execution_result_envelopes,
    execution_result_states,
)

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun

_APPROVAL = {"waiting_approval", "awaiting_approval", "pending_approval"}
_WAITING = _APPROVAL | {"waiting_user", "waiting_input", "waiting_auth"}
_ACTIVE = {"running", "processing", "accepted", "submitted", "retrying", "pending"}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _run_evidence_snapshot(run: AgentRun) -> dict:
    """Specialized CAS validates source facts, excluding their derived views."""
    snapshot = copy.deepcopy(run.to_dict())
    for key in STATE_DIMENSION_FIELDS:
        snapshot.pop(key)
    return snapshot


def valid_stream_interruption_update(run: AgentRun, previous: AgentRun) -> bool:
    """The CAS seam may add an observation marker, never rewrite execution facts."""
    before, after = _run_evidence_snapshot(previous), _run_evidence_snapshot(run)
    if previous.status not in {
        "queued",
        "planning",
        "running",
        "retrying",
        "blocked",
        "cancelled",
        "paused",
    }:
        return False
    if previous.status == "blocked" and not previous.metadata.get("stream_interruption"):
        return False
    if run.status not in {"running", "blocked", "cancelled", "paused"}:
        return False
    state = run.metadata.get("stream_interruption")
    if not isinstance(state, dict) or state.get("replay_allowed") is not False:
        return False
    if (
        state.get("business_outcome") != "unknown"
        or run.final_output.get("stream_interruption") != state
    ):
        return False
    if run.status in {"cancelled", "paused"} and (
        (previous.metadata.get("control") or {}).get("state") != run.status
        or previous.status != run.status
    ):
        return False
    if run.status not in {"cancelled", "paused"} and (run.status == "running") != bool(
        state.get("worker_pending")
    ):
        return False
    recovery = previous.metadata.get("recovery")
    recovery = recovery if isinstance(recovery, dict) else {}
    if run.metadata.get("non_retryable") is not True or run.metadata.get("recovery") != {
        **recovery,
        "state": "manual_reconciliation_required",
        "stream_interruption": state,
    }:
        return False
    for snapshot in (before, after):
        snapshot["metadata"] = {
            key: value
            for key, value in snapshot["metadata"].items()
            if key not in {"non_retryable", "recovery"}
        }
    for key in ("metadata", "final_output"):
        before[key] = {k: v for k, v in before[key].items() if k != "stream_interruption"}
        after[key] = {k: v for k, v in after[key].items() if k != "stream_interruption"}
    events = after.pop("events")
    prior_events = before.pop("events")
    if len(events) != len(prior_events) + 1 or events[:-1] != prior_events:
        return False
    if events[-1].get("event_type") != "run.observation_interrupted":
        return False
    for key in ("status", "updated_at"):
        before.pop(key)
        after.pop(key)
    return before == after


def valid_control_update(run: AgentRun, previous: AgentRun) -> bool:
    """Accept precisely the lifecycle's pause/cancel delta, including its replay gate."""
    from app.application.agent_orchestrator.run_lifecycle import RunLifecycleMixin

    control = run.metadata.get("control") or {}
    if run.status not in {"paused", "cancelled"} or control.get("state") != run.status:
        return False
    expected = copy.deepcopy(previous)
    RunLifecycleMixin._mark_controlled(
        expected,
        "pause" if run.status == "paused" else "cancel",
        requested_by=control.get("requested_by", ""),
        command_id=control.get("command_id", ""),
    )
    if run.status == "paused":
        expected.metadata["control"]["resume_status"] = (
            previous.status
            if previous.status
            in {"waiting_user", "waiting_approval", "waiting_input", "waiting_auth"}
            else "running"
        )
    before, after = _run_evidence_snapshot(expected), _run_evidence_snapshot(run)
    events = after.pop("events")
    before.pop("events")
    original = [event.to_dict() for event in previous.events]
    if events[: len(original)] != original or any(
        event.get("event_type") not in {"run.paused", "run.cancelled"}
        for event in events[len(original) :]
    ):
        return False
    before.pop("updated_at")
    after.pop("updated_at")
    return before == after


def valid_stream_tool_audit_update(run: AgentRun, previous: AgentRun) -> bool:
    before, after = _run_evidence_snapshot(previous), _run_evidence_snapshot(run)
    old = before["metadata"].pop("stream_tool_audit", [])
    new = after["metadata"].pop("stream_tool_audit", [])
    if len(new) != len(old) + 1 or new[:-1] != old:
        return False
    events, prior_events = after.pop("events"), before.pop("events")
    if len(events) != len(prior_events) + 1 or events[:-1] != prior_events:
        return False
    if events[-1].get("event_type") != "tool.receipt_observed":
        return False
    before.pop("updated_at")
    after.pop("updated_at")
    return before == after


def preserve_phase_evidence(run: Any, previous: Any, *, cas: bool) -> None:
    """A delayed ordinary save cannot replace another phase's committed facts.

    Runtime/goal/delivery writers already use the existing whole-run SQL CAS.
    Execution and approval retain their original receipt-specific write paths.
    """
    for key in (
        "trace_quality_contract",
        "decomposition_quality_contract",
        "runtime_decomposition_policy",
        "runtime_decomposition_policy_digest",
        "_xiaox_developer_instructions",
        "runtime_developer_instruction_digest",
        "runtime_replanning_strategy_digest",
        "runtime_planning_source_sha",
    ):
        if key in previous.metadata:
            if key in run.metadata and run.metadata[key] != previous.metadata[key]:
                raise ValueError("frozen quality contract cannot change")
            run.metadata[key] = copy.deepcopy(previous.metadata[key])
    if previous.metadata.get("runtime_goal_contract") is not None:
        original = previous.metadata["runtime_goal_contract"]
        current = run.metadata.get("runtime_goal_contract", original)
        if cas and current != original:
            if original.get("obligations") is not None or current.get("obligations") is None:
                raise ValueError("original goal contract cannot change")
            from app.application.agent_runtime.goal_admission import require_goal_inventory

            require_goal_inventory(run)
        elif not cas:
            for key in (
                "runtime_goal_contract",
                "runtime_goal_digest",
                "runtime_goal_inventory_task",
            ):
                if key in previous.metadata:
                    run.metadata[key] = copy.deepcopy(previous.metadata[key])
                else:
                    run.metadata.pop(key, None)
    old_inventory = previous.metadata.get("runtime_goal_inventory_task")
    if cas and old_inventory:
        new_inventory = run.metadata.get("runtime_goal_inventory_task")
        if not isinstance(new_inventory, dict) or any(
            new_inventory.get(key) != old_inventory.get(key)
            for key in ("version", "job_id", "goal_digest", "input_digest", "answers")
        ):
            raise ValueError("original goal inventory input cannot change")
        if old_inventory.get("state") == "frozen" and any(
            new_inventory.get(key) != old_inventory.get(key)
            for key in ("state", "phase", "request", "request_digest", "inventory_digest")
        ):
            raise ValueError("frozen goal inventory cannot change")
    for key in ("decomposition_plan_history", "decomposition_sdk_plan_history"):
        old = previous.metadata.get(key, [])
        new = run.metadata.get(key, [])
        if not isinstance(old, list) or not isinstance(new, list):
            raise ValueError("decomposition evidence history must be a list")
        common = min(len(old), len(new))
        if old[:common] != new[:common]:
            raise ValueError("committed decomposition evidence cannot change")
        if old or new:
            # Late writers may have an old prefix, never permission to erase it.
            run.metadata[key] = copy.deepcopy(new if len(new) >= len(old) else old)
    if not cas:
        for key in (
            "xiaox_runtime",
            "runtime_requests",
            "runtime_current_request_key",
            "runtime_goal_verification_task",
            "runtime_goal_verification",
            "delivery_receipts",
            "delivery_acceptances",
        ):
            if key in previous.metadata:
                run.metadata[key] = copy.deepcopy(previous.metadata[key])
            elif key == "runtime_current_request_key":
                run.metadata.pop(key, None)
        if "xiaox_result" in previous.final_output:
            run.final_output["xiaox_result"] = copy.deepcopy(previous.final_output["xiaox_result"])
    for key in ("approval_receipt", "approval_decision", "approval_timeout"):
        if key in previous.metadata and key not in run.metadata and not cas:
            run.metadata[key] = copy.deepcopy(previous.metadata[key])
    receipts = copy.deepcopy(_mapping(previous.metadata.get("delivery_receipts")))
    for key, receipt in _mapping(run.metadata.get("delivery_receipts")).items():
        old = _mapping(receipts.get(key))
        if (
            old.get("state") == "delivered"
            and isinstance(old.get("message_ids"), list)
            and bool(old["message_ids"])
            and all(type(item) is int and item > 0 for item in old["message_ids"])
            and old.get("result_digest") == _mapping(receipt).get("result_digest")
            and all(
                old.get(name) == _mapping(receipt).get(name)
                for name in ("run_id", "turn_id", "scope")
            )
        ):
            continue
        receipts[key] = copy.deepcopy(receipt)
    if receipts:
        run.metadata["delivery_receipts"] = receipts


def _child_receipts(run: Any) -> list[dict[str, Any]]:
    calls = _mapping(_mapping(run.metadata.get("xiaox_runtime")).get("calls"))
    if calls:
        return [
            {"call_id": key, **value} for key, value in calls.items() if isinstance(value, dict)
        ]
    return [
        row
        for row in _mapping(run.final_output.get("xiaox_result")).get("business_receipts", [])
        if isinstance(row, dict)
    ]


def _raw_execution(output: dict[str, Any], *, running: bool = False) -> str:
    """Inspect the original executor envelope, excluding verifier verdicts."""
    envelopes = list(execution_result_envelopes(output, include_execution=True))
    states = set().union(*(execution_result_states(item) for item in envelopes))
    if states & {"unknown", "interrupted", "timeout", "timed_out"} or any(
        item.get("outcome_unknown")
        or item.get("requires_reconciliation")
        or item.get("reconciliation_required")
        for item in envelopes
    ):
        return "unknown"
    if states & {"partial", "partial_success"}:
        return "partial"
    if states & _APPROVAL or any(item.get("pending_approval") for item in envelopes):
        return "not_started"
    if states & _WAITING or any(item.get("needs_user_input") for item in envelopes):
        return "waiting"
    if states & _ACTIVE:
        return "running"
    if "queued" in states or "planning" in states:
        return "queued"
    if "paused" in states:
        return "paused"
    if any(item.get("execution_started") is False for item in envelopes) or states & {
        "not_started",
        "rejected",
        "expired",
    }:
        return "not_started"
    if states & {"cancelled", "canceled"}:
        return "cancelled"
    if states & {"failed", "blocked"}:
        return "failed" if "failed" in states else "unknown"
    if "completed" in states or output.get("success") is True or output.get("ok") is True:
        return "completed"
    if output.get("success") is False or output.get("ok") is False:
        return "failed"
    return "running" if running else "unknown"


def _execution_status(run: Any, children: list[dict[str, Any]]) -> str:
    native = _mapping(run.metadata.get("xiaox_runtime"))
    decision = _mapping(run.metadata.get("approval_decision"))
    latest = {call.step_id: call for call in run.tool_calls}
    states = []
    for step in run.steps:
        if step.status == "skipped" or (step.tool_id, step.action) == ("clarify", "ask"):
            continue
        call = latest.get(step.step_id)
        if call is not None:
            states.append(_raw_execution(call.output, running=call.status == "running"))
        elif step.status in {"pending", "waiting_user"} or (
            decision.get("decision") in {"rejected", "expired"}
            and decision.get("step_id") == step.step_id
        ):
            states.append("not_started")
    # Parent tool-call projections can contain a verifier's withheld output.
    # Original child calls, or an explicit host-produced phase fact, take priority.
    if children:
        states = []
        for row in children:
            receipt = _mapping(row.get("receipt"))
            phases = _mapping(receipt.get("state_dimensions"))
            calls = receipt.get("tool_calls") or []
            raw = [
                _raw_execution(
                    _mapping(call.get("output")), running=call.get("status") == "running"
                )
                for call in calls
                if isinstance(call, dict)
            ]
            if raw:
                states.extend(raw)
            elif phases.get("execution_status") in {
                "not_started",
                "queued",
                "running",
                "waiting",
                "paused",
                "completed",
                "partial",
                "failed",
                "cancelled",
                "unknown",
            }:
                states.append(phases["execution_status"])
            elif receipt.get("verified") is True and receipt.get("status") == "completed":
                states.append("completed")
            else:
                states.append(_raw_execution(receipt))
    if "unknown" in states:
        return "unknown"
    if (
        native.get("coordinator_active")
        and native.get("active_phase") == "execution"
        and native.get("runtime_status") == "running"
    ):
        return "running"
    if "partial" in states or "completed" in states and set(states) & {"failed", "cancelled"}:
        return "partial"
    for state in ("running", "waiting", "paused", "queued", "failed", "cancelled"):
        if state in states:
            return state
    if states:
        if all(state == "completed" for state in states):
            return "completed"
        return "partial" if "completed" in states else "not_started"
    # Starting review proves that the executor produced this candidate. A later
    # verifier crash/cancellation cannot turn that completed execution into failure.
    if _mapping(run.metadata.get("runtime_goal_verification_task")).get("input_digest"):
        return "completed"
    if native.get("waiting_input"):
        return "waiting"
    runtime_status = native.get("runtime_status")
    if runtime_status in {"completed", "failed", "cancelled", "paused"}:
        return str(runtime_status)
    if runtime_status == "not_started":
        return "queued" if run.status == "queued" else "not_started"
    if run.metadata.get("approval_decision") or run.metadata.get("approval_timeout"):
        return "not_started"
    return {
        "queued": "queued",
        "planning": "not_started",
        "running": "running",
        "retrying": "running",
        "waiting_user": "waiting",
        "paused": "paused",
        "cancelled": "cancelled",
    }.get(run.status, "unknown")


def run_requires_input(run: Any) -> bool:
    """Generic waits and authorization prompts do not imply missing user input."""
    if run.status not in {"waiting_user", "waiting_input"}:
        return False
    if run.status == "waiting_input" or _mapping(run.metadata.get("xiaox_runtime")).get(
        "waiting_input"
    ):
        return True
    waiting = [step for step in run.steps if step.status == "waiting_user"]
    if any((step.tool_id, step.action) == ("clarify", "ask") for step in waiting):
        return True
    outputs = [
        run.final_output,
        _mapping(run.final_output.get("xiaox_result")),
        *(step.output for step in waiting),
        *(_mapping(row.get("receipt")) for row in _child_receipts(run)),
    ]
    return any(
        item.get("needs_user_input") is True
        or execution_result_states(item) & {"waiting_input", "awaiting_input"}
        for output in outputs
        for item in execution_result_envelopes(output)
    )


def _requested_step_approval(run: Any, step: Any) -> bool:
    for event in run.events:
        data = event.data
        if event.run_id != run.run_id or data.get("step_id") != step.step_id:
            continue
        if event.event_type in {"task.approval_required", "approval.requested"}:
            return True
        if (
            event.event_type == "step.waiting_user"
            and not data.get("reason")
            and (data.get("tool_id"), data.get("action"), data.get("risk"))
            == (step.tool_id, step.action, step.risk)
            and data.get("idempotent") is step.idempotent
        ):
            return True
    return False


def _approval_status(run: Any, children: list[dict[str, Any]]) -> str:
    receipts = [_mapping(row.get("receipt")) for row in children]
    child_states = set()
    for receipt in receipts:
        phase = _mapping(receipt.get("state_dimensions")).get("approval_status")
        if phase in {"pending", "rejected", "expired", "unknown", "approved", "not_required"}:
            child_states.add(phase)
        elif receipt.get("pending_approval") is True:
            child_states.add("pending")
    decision = _mapping(run.metadata.get("approval_decision"))
    if decision.get("decision") in {"rejected", "expired"}:
        return str(decision["decision"])
    if run.status == "waiting_user" and run.metadata.get("approval_timeout"):
        return "expired"
    if "pending" in child_states:
        return "pending"
    for step in run.steps:
        if step.status != "waiting_user" or (step.tool_id, step.action) == ("clarify", "ask"):
            continue
        envelopes = list(execution_result_envelopes(step.output))
        if any(item.get("needs_user_input") or item.get("requires_token") for item in envelopes):
            continue
        if any(item.get("requires_user_decision") is True for item in envelopes):
            from app.application.agent_orchestrator.result_verification import (
                latest_step_call,
                preview_continuation_params,
            )

            call = latest_step_call(run, step)
            if (
                call is not None
                and step.output == call.output
                and step.params == preview_continuation_params(run, step, call)
            ):
                return "pending"
            continue
        if (
            _requested_step_approval(run, step)
            or step.risk == "high"
            or any(
                item.get("pending_approval") or execution_result_states(item) & _APPROVAL
                for item in envelopes
            )
        ):
            return "pending"
    receipt = _mapping(run.metadata.get("approval_receipt"))
    if receipt:
        step = next((step for step in run.steps if step.step_id == receipt.get("step_id")), None)
        if step is not None and (
            receipt.get("tool_id"),
            receipt.get("action"),
            receipt.get("params_sha256"),
        ) == (step.tool_id, step.action, canonical_digest(step.params)):
            return "approved"
        return "unknown"
    for state in ("pending", "rejected", "expired", "unknown", "approved"):
        if state in child_states:
            return state
    return "not_required"


def _verification_status(run: Any, children: list[dict[str, Any]]) -> str:
    job = _mapping(run.metadata.get("runtime_goal_verification_task"))
    if job.get("state") in {"running", "pending", "blocked", "cancelled"}:
        return str(job["state"])
    if job.get("state") == "needs_work":
        return "failed"
    report = _mapping(run.metadata.get("runtime_goal_verification"))
    if report:
        if report.get("status") == "verified" and report.get("accepted") is True:
            from app.domain.task_lifecycle.agent_runtime_contract import goal_report_coverage
            from app.domain.task_lifecycle.agent_runtime_results import hierarchy_report_verified

            output = str(
                job.get("output")
                or _mapping(run.final_output.get("xiaox_result")).get("goal_response")
                or ""
            )
            valid = goal_report_coverage(
                run.metadata.get("runtime_goal_contract"),
                children,
                output,
                goal_answers(run),
                report,
            )["completed"] and hierarchy_report_verified(run.metadata, children, report)
            return "passed" if valid else "inconclusive"
        return "failed" if report.get("status") in {"needs_work", "failed"} else "inconclusive"
    if run.steps:
        from app.application.agent_orchestrator.result_verification import summarize_verification

        report = summarize_verification(run)
        state = report["status"]
        if state in {"verified", "not_required"} and report["accepted"]:
            return "passed" if state == "verified" else "not_required"
        return {"failed": "failed", "pending": "pending", "inconclusive": "inconclusive"}.get(
            state, "not_started"
        )
    return "not_started"


def run_state_dimensions(run: Any) -> dict[str, str]:
    """Pure, repeatable snapshot; serialized phase assertions are never inputs."""
    children = _child_receipts(run)
    execution = _execution_status(run, children)
    approval = _approval_status(run, children)
    verification = _verification_status(run, children)
    from app.application.ai_chat.queued_chat_delivery import queued_delivery_status

    delivered = queued_delivery_status(run)
    result = _mapping(run.final_output.get("xiaox_result"))
    publishable = run.status == "completed" and verification in {"passed", "not_required"}
    if run.metadata.get("runtime_type") == "xiaox":
        publishable = publishable and result.get("ok") is True
    delivery = (
        delivered
        if delivered is not None
        else "ready"
        if publishable
        else "withheld"
        if execution in {"completed", "partial"}
        else "not_started"
    )
    # A persisted status notification is not delivery of an unverified result.
    if delivery == "delivered" and not publishable:
        delivery = "withheld"
    return {
        "state_protocol": STATE_DIMENSION_PROTOCOL,
        **dict(zip(STATE_DIMENSION_FIELDS, (execution, approval, verification, delivery))),
    }
