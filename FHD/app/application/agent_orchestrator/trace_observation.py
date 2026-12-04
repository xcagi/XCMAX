"""Versioned observation glue over the existing AgentRun SQL event ledger.

No observer owns execution, permissions or a second event store. SDK text,
reasoning, arguments and results are deliberately absent from this projection.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter
from typing import TYPE_CHECKING, Any

from app.infrastructure.xiaox.lifecycle import METHODS as NATIVE_METHODS
from app.infrastructure.xiaox.lifecycle import PROTOCOL as NATIVE_PROTOCOL
from app.infrastructure.xiaox.lifecycle import RuntimeEventUnchanged, reduce_runtime_event

if TYPE_CHECKING:
    from .run_events import RunEvent
    from .run_models import AgentRun

OBSERVATION_PROTOCOL = "agent-loop-observation.v1"
ENVELOPE_KEY = "_loop_observation"
SDK_METHODS = frozenset(
    {"turn/started", "turn/completed", "item/started", "item/completed", "turn/plan/updated"}
)


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def stamp_event(run: AgentRun, event: RunEvent) -> None:
    """Sequence every canonical entry path before its ordinary SQL transaction."""
    # "observation" is already the frozen enterprise business measurement.
    # Never replace that evidence with transport/integrity bookkeeping.
    event.data[ENVELOPE_KEY] = {
        "protocol": OBSERVATION_PROTOCOL,
        "sequence": len(run.events) + 1,
        "previous_event_id": run.events[-1].event_id if run.events else "",
    }


def reconcile_appended_events(run: AgentRun, previous: AgentRun | None) -> None:
    """Order newly merged events under the existing SQL lock; keep old facts intact.

    Two writers may have observed the same predecessor before serializing. Only
    unpublished additions are sequenced against the preserved committed prefix.
    """
    persisted = {event.event_id for event in previous.events} if previous is not None else set()
    for index, event in enumerate(run.events):
        if (
            event.event_id not in persisted
            and _object(event.data.get(ENVELOPE_KEY)).get("protocol") == OBSERVATION_PROTOCOL
        ):
            event.data[ENVELOPE_KEY] = {
                "protocol": OBSERVATION_PROTOCOL,
                "sequence": index + 1,
                "previous_event_id": run.events[index - 1].event_id if index else "",
            }
    old = (previous.metadata.get("loop_observation") or {}) if previous is not None else {}
    incoming = run.metadata.get("loop_observation") or {}
    if old or incoming:
        state = {**copy.deepcopy(old), **incoming}
        state["duplicate_deliveries"] = max(
            int(old.get("duplicate_deliveries", 0)), int(incoming.get("duplicate_deliveries", 0))
        )
        state["identity_conflicts"] = sorted(
            set(old.get("identity_conflicts", [])) | set(incoming.get("identity_conflicts", []))
        )
        positions = {event.event_id: index + 1 for index, event in enumerate(run.events)}
        checkpoint = copy.deepcopy(incoming.get("checkpoint") or {})
        if (
            checkpoint.get("last_event_id") not in persisted
            and checkpoint.get("last_event_id") in positions
        ):
            checkpoint["event_count"] = positions[checkpoint["last_event_id"]]
        previous_checkpoint = old.get("checkpoint") or {}
        if positions.get(str(previous_checkpoint.get("last_event_id") or ""), 0) > positions.get(
            str(checkpoint.get("last_event_id") or ""), 0
        ):
            checkpoint = copy.deepcopy(previous_checkpoint)
        if checkpoint:
            state["checkpoint"] = checkpoint
        run.metadata["loop_observation"] = state


def sdk_event_summary(event: dict[str, Any], *, round_number: int) -> dict[str, Any] | None:
    """Project public SDK lifecycle/plan facts, never private reasoning content."""
    method = event.get("method")
    if method not in SDK_METHODS:
        return None
    payload = event.get("payload") or {}
    item = payload.get("item") or {}
    data: dict[str, Any] = {
        "thread_id": str(event.get("thread_id") or ""),
        "turn_id": str(event.get("turn_id") or ""),
        "item_id": str(event.get("item_id") or item.get("id") or ""),
        "item_type": str(item.get("type") or ""),
        "status": str((payload.get("turn") or {}).get("status") or item.get("status") or ""),
        "round": round_number,
        "payload_digest": _digest(payload),
    }
    if item.get("type") == "mcpToolCall":
        data.update(
            tool_id=str(item.get("server") or "")[:128],
            action=str(item.get("tool") or "")[:128],
            effect="unverified_sdk_observation",
        )
    if method == "turn/plan/updated":
        plan = payload.get("plan") or []
        steps = [step for step in plan if isinstance(step, dict)] if isinstance(plan, list) else []
        data.update(
            plan_digest=_digest(plan),
            step_count=len(steps),
            step_status_counts=dict(
                Counter(
                    step.get("status")
                    if step.get("status") in {"pending", "inProgress", "completed"}
                    else "unknown"
                    for step in steps
                )
            ),
        )
    return data


def record_sdk_event(
    run: AgentRun,
    metadata: dict[str, Any],
    event: dict[str, Any],
    *,
    round_number: int,
) -> dict[str, Any] | None:
    """Reuse the canonical lifecycle; append only the separate plan projection.

    Native events keep their original generation/attempt and SQL no-op contract.
    A plan observation cannot admit a turn or change the active lifecycle.
    """
    if event.get("method") in NATIVE_METHODS:
        try:
            reduce_runtime_event(
                run,
                metadata,
                event,
                generation=int(metadata.get("generation") or 0),
                host_attempt=round_number,
            )
        except RuntimeEventUnchanged:
            return None
        return dict(run.events[-1].data)
    data = sdk_event_summary(event, round_number=round_number)
    if data is None:
        return None
    from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    turn = ((metadata.get("lifecycle") or {}).get("turns") or {}).get(data["turn_id"]) or {}
    if (
        run.status in AGENT_TERMINAL_STATES
        or metadata.get("revoked") is True
        or data["thread_id"] != metadata.get("thread_id")
        or data["turn_id"] != metadata.get("turn_id")
        or turn.get("state") != "running"
        or (turn.get("generation"), turn.get("host_attempt"))
        != (metadata.get("generation"), round_number)
    ):
        raise XiaoxBindingError("runtime_event_conflict", "计划观察未绑定当前已授权原生轮次")
    data.update(generation=turn["generation"], host_attempt=turn["host_attempt"])
    method = str(event["method"])
    key = _digest(
        [
            run.run_id,
            data["thread_id"],
            data["turn_id"],
            method,
            data["item_id"],
            data.get("plan_digest", ""),
        ]
    )
    event_id = "evt_" + key[:32]
    existing = next((row for row in run.events if row.event_id == event_id), None)
    if existing is not None:
        if existing.data.get("payload_digest") != data["payload_digest"]:
            raise XiaoxBindingError("runtime_event_conflict", "相同计划身份出现不同原始观察")
        return None
    data.update(
        native_key=key,
        goal_digest=str(run.metadata.get("runtime_goal_digest") or ""),
    )
    if method == "turn/plan/updated":
        data["plan_version"] = 1 + sum(
            row.event_type == "runtime.xiaox.turn.plan.updated" for row in run.events
        )
        contract = run.metadata.get("runtime_goal_contract") or {}
        data["constraints_digest"] = _digest((contract.get("scope") or {}).get("constraints", {}))
    recorded = run.add_event(
        "runtime.xiaox." + method.replace("/", "."), data=data, event_id=event_id
    )
    if method == "turn/plan/updated":
        # Keep the public SDK plan only in the original tenant-owned SQL run.
        # Explanations/reasoning never enter this snapshot or exported events.
        # Its claimed statuses remain model observations, not business receipts.
        run.metadata.setdefault("decomposition_sdk_plan_history", []).append(
            {
                "event_id": event_id,
                **{
                    key: data[key]
                    for key in (
                        "plan_version",
                        "plan_digest",
                        "payload_digest",
                        "goal_digest",
                        "constraints_digest",
                        "thread_id",
                        "turn_id",
                        "generation",
                        "host_attempt",
                    )
                },
                "plan": copy.deepcopy((event.get("payload") or {}).get("plan") or []),
            }
        )
    return dict(recorded.data)


def inspect_observation(run: AgentRun) -> dict[str, Any]:
    """Read-only integrity checks; a complete trace never proves business success."""
    from .task_context import ensure_run_trace

    context = ensure_run_trace(run, live=False)
    findings: list[dict[str, str]] = []
    ids = {event.event_id for event in run.events}
    seen: set[str] = set()
    turns: dict[tuple[str, str], dict[str, Any]] = {}
    observed = 0

    def fail(code: str, event_id: str = "") -> None:
        findings.append({"code": code, "event_id": event_id})

    for index, event in enumerate(run.events):
        if event.event_id in seen:
            fail("event_duplicate", event.event_id)
        seen.add(event.event_id)
        data = event.data
        raw_envelope = data.get(ENVELOPE_KEY)
        if ENVELOPE_KEY not in data:
            legacy = _object(data.get("observation"))
            raw_envelope = legacy if legacy.get("protocol") == OBSERVATION_PROTOCOL else None
        envelope = _object(raw_envelope)
        if raw_envelope is not None and not isinstance(raw_envelope, dict):
            fail("observation_envelope_invalid", event.event_id)
            continue
        if envelope.get("protocol") != OBSERVATION_PROTOCOL:
            continue
        observed += 1
        if type(envelope.get("sequence")) is not int or envelope["sequence"] != index + 1:
            fail("event_sequence_discontinuous", event.event_id)
        if event.sequence and event.sequence != envelope.get("sequence"):
            fail("event_sequence_discontinuous", event.event_id)
        expected_previous = run.events[index - 1].event_id if index else ""
        if envelope.get("previous_event_id") != expected_previous:
            previous = envelope.get("previous_event_id")
            fail("event_missing" if previous not in ids else "event_out_of_order", event.event_id)
        if event.run_id != run.run_id or any(
            data.get(key) != context[key] for key in ("run_id", "trace_id", "task_id")
        ):
            fail("event_correlation_broken", event.event_id)
        if not (data.get("native_key") or data.get("protocol") == NATIVE_PROTOCOL):
            continue
        if not data.get("thread_id") or not data.get("turn_id"):
            fail("native_identity_missing", event.event_id)
        turn = turns.setdefault(
            (str(data.get("thread_id")), str(data.get("turn_id"))),
            {"started": False, "completed": False, "items": set()},
        )
        if event.event_type == "runtime.xiaox.turn.started":
            if turn["started"]:
                fail("turn_duplicate_start", event.event_id)
            turn["started"] = True
        else:
            if not turn["started"]:
                fail("turn_start_missing", event.event_id)
            if turn["completed"]:
                fail("event_after_turn_completion", event.event_id)
            if event.event_type == "runtime.xiaox.turn.completed":
                turn["completed"] = True
                if turn["items"]:
                    fail("item_completion_missing", event.event_id)
            elif event.event_type == "runtime.xiaox.item.started":
                turn["items"].add(data["item_id"])
            elif event.event_type == "runtime.xiaox.item.completed":
                if data["item_id"] not in turn["items"]:
                    fail("item_start_missing", event.event_id)
                turn["items"].discard(data["item_id"])
    state = _object(run.metadata.get("loop_observation"))
    for event_id in state.get("identity_conflicts", []):
        fail("native_identity_conflict", event_id)
    checkpoint = _object(state.get("checkpoint"))
    if state.get("checkpoint") is not None and not isinstance(state["checkpoint"], dict):
        fail("checkpoint_invalid")
    count = checkpoint.get("event_count")
    if type(count) is int and (
        count > len(run.events)
        or count < 1
        or run.events[count - 1].event_id != checkpoint.get("last_event_id")
    ):
        fail("checkpoint_evidence_missing")
    closed = {
        (str(row.data.get("thread_id")), str(row.data.get("turn_id"))): row.data.get(
            "runtime_status"
        )
        for row in run.events
        if row.event_type == "runtime.xiaox.finished"
    }
    for identity, turn in turns.items():
        if not turn["completed"] and closed.get(identity) == "completed":
            fail("turn_completion_missing")
    executing_thread = ""
    observed_turns: set[str] = set()
    for row in run.events:
        if row.event_type == "runtime.xiaox.started":
            executing_thread = str(row.data.get("thread_id") or "")
            observed_turns = set()
        elif (
            row.event_type == "runtime.xiaox.turn.started"
            and row.data.get("thread_id") == executing_thread
            and (row.data.get("native_key") or row.data.get("protocol") == NATIVE_PROTOCOL)
        ):
            observed_turns.add(str(row.data.get("turn_id") or ""))
        elif row.event_type == "runtime.xiaox.finished":
            if (
                executing_thread
                and row.data.get("runtime_status") == "completed"
                and not observed_turns
            ):
                fail("native_round_evidence_missing", row.event_id)
            executing_thread = ""
    incomplete = any(
        not turn["completed"] and identity not in closed for identity, turn in turns.items()
    )
    return {
        "protocol": OBSERVATION_PROTOCOL,
        "scope": "canonical_sql_event_lifecycle",
        "status": "FAIL"
        if findings
        else "PASS"
        if observed == len(run.events) and observed and not incomplete
        else "BLOCKED",
        "event_count": len(run.events),
        "observed_event_count": observed,
        "legacy_event_count": len(run.events) - observed,
        "round_count": len(turns),
        "findings": findings,
        "duplicate_deliveries": int(state.get("duplicate_deliveries", 0)),
    }


def record_runtime_exit(run: AgentRun, result: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    """Bind outcome observation to actual independent verification and receipts."""
    from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

    verification = run.metadata.get("runtime_goal_verification") or {}
    if not run.events or run.events[-1].event_type != "runtime.xiaox.finished":
        raise ValueError("runtime exit requires the original terminal observation")
    run.events[-1].data.update(
        {
            "thread_id": str(result.get("thread_id") or ""),
            "turn_id": str(
                result.get("turn_id")
                or (run.metadata.get("xiaox_runtime") or {}).get("turn_id")
                or ""
            ),
            "exit_reason": str(result.get("exit_status") or "unknown"),
            "goal_digest": str(run.metadata.get("runtime_goal_digest") or ""),
            "verification_status": str(verification.get("status") or "unavailable"),
            "verification_digest": str(verification.get("report_digest") or ""),
            "business_completed": result.get("business_completed") is True,
            "verified_receipt_count": sum(receipt_verified(row) for row in rows),
            "receipt_count": len(rows),
            "receipt_digest": _digest(rows),
        }
    )
    state = run.metadata.setdefault("loop_observation", {})
    state["checkpoint"] = {
        "event_count": len(run.events),
        "last_event_id": run.events[-1].event_id,
    }
    state["integrity"] = inspect_observation(run)


def record_runtime_progress(run: AgentRun, rows: list[dict[str, Any]], *, turn_id: str) -> None:
    """Measure progress from verified original receipts, never SDK item text."""
    from app.domain.task_lifecycle.agent_runtime_results import receipt_state, receipt_verified

    verified = {
        str(row["call_id"]): _digest(row)
        for row in rows
        if row.get("call_id") and receipt_verified(row)
    }
    previous: dict[str, Any] = next(
        (
            event.data.get("verified_receipt_digests", {})
            for event in reversed(run.events)
            if event.event_type == "runtime.observation.progress"
        ),
        {},
    )
    changed = sorted(key for key, value in verified.items() if previous.get(key) != value)
    run.add_event(
        "runtime.observation.progress",
        data={
            "turn_id": turn_id,
            "goal_digest": str(run.metadata.get("runtime_goal_digest") or ""),
            "progress_kind": "verified_receipt_change" if changed else "no_verified_progress",
            "changed_receipt_ids": changed,
            "verified_receipt_digests": verified,
            "unsettled_receipt_count": sum(receipt_state(row) == "unknown" for row in rows),
        },
    )


import math
from graphlib import CycleError, TopologicalSorter

from app.domain.task_lifecycle.adapters import SUCCEEDED_STATES
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_answers,
    goal_report_coverage,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.agent_runtime_results import model_unsettled, receipt_verified

TRACE_QUALITY_PROTOCOL = "xcagi.trace-quality.v1"
_KEY = "trace_quality_contract"
_RULES = (
    "original_request_preserved",
    "observation_complete",
    "plan_dependencies_valid",
    "tool_receipts_bound",
    "no_duplicate_write_receipts",
    "original_goal_verified",
    "model_usage_settled",
)


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _request_identity(run: Any) -> str:
    return str(
        canonical_digest(
            {
                "run_id": run.run_id,
                "owner": run.user_id,
                "message": run.message,
                "input": run.metadata.get("_xiaox_input_data"),
            }
        )
    )


def freeze_trace_rules(run: Any) -> dict:
    """The actual runtime start freezes rules once, before any SDK action.

    Old rules are not overwritten on resume or silently upgraded during a rollout.
    The SQL run owns their persistence together with its start event.
    """
    if _KEY not in run.metadata:
        body = {
            "protocol": TRACE_QUALITY_PROTOCOL,
            "rules": list(_RULES),
            "request_sha256": _request_identity(run),
            "task_kind": "action_plan"
            if run.metadata.get("runtime_requested_deliverable") == "action_plan"
            else "execution",
        }
        run.metadata[_KEY] = {**body, "sha256": canonical_digest(body)}
    return copy.deepcopy(run.metadata[_KEY])


def _rules_valid(run: Any) -> bool:
    contract = _dict(run.metadata.get(_KEY))
    return bool(
        set(contract) == {"protocol", "rules", "request_sha256", "task_kind", "sha256"}
        and contract.get("protocol") == TRACE_QUALITY_PROTOCOL
        and contract.get("rules") == list(_RULES)
        and contract.get("task_kind") in {"execution", "action_plan"}
        and contract.get("request_sha256") == _request_identity(run)
        and contract.get("sha256")
        == canonical_digest({key: value for key, value in contract.items() if key != "sha256"})
    )


def _plan_valid(run: Any) -> bool:
    nodes = [step.node_id for step in run.steps]
    ids = [step.step_id for step in run.steps]
    if len(set(nodes)) != len(nodes) or len(set(ids)) != len(ids):
        return False
    graph = {step.node_id: set(step.depends_on) for step in run.steps}
    if any(not node or not deps <= set(nodes) for node, deps in graph.items()):
        return False
    try:
        tuple(TopologicalSorter(graph).static_order())
        return True
    except CycleError:
        return False


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def original_goal_receipt_rows(run: Any) -> list[dict]:
    runtime = _dict(run.metadata.get("xiaox_runtime"))
    return [
        {**row, "call_id": key}
        for key, row in _dict(runtime.get("calls")).items()
        if isinstance(row, dict)
    ]


def _goal_result(run: Any, rows: list[dict]) -> dict:
    try:
        validate_runtime_goal(run)
    except (TypeError, ValueError, KeyError):
        return {"completed": False, "required": 0, "verified": 0, "mode": "unknown"}
    result = _dict(run.final_output.get("xiaox_result")) or run.final_output
    contract = run.metadata["runtime_goal_contract"]
    coverage = goal_report_coverage(
        contract,
        rows,
        str(result.get("goal_response", result.get("output")) or ""),
        goal_answers(run),
        run.metadata.get("runtime_goal_verification"),
    )
    return {
        **{key: coverage[key] for key in ("completed", "required", "verified", "mode")},
        "inventory_sha256": _dict(contract.get("obligations")).get("digest"),
    }


def grade_trace(run: Any) -> dict:
    """Recompute process and result facts without retrying a model or tool.

    The diagnostic process score is not an L-level or a production acceptance.
    Even a PASS requires the existing independent gates for release or learning.
    """
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.application.agent_orchestrator.trace_observation import inspect_observation

    runtime = _dict(run.metadata.get("xiaox_runtime"))
    rows = original_goal_receipt_rows(run)
    observation = inspect_observation(run)
    goal = _goal_result(run, rows)
    verification = summarize_verification(run)
    call_ids = [call.call_id for call in run.tool_calls]
    writes = Counter(
        (call.step_id, call.metadata["verification_contract"].get("input_sha256"))
        for call in run.tool_calls
        if call.status == "completed"
        and _dict(call.metadata.get("verification_contract")).get("read_only") is False
        and call.output.get("success") is True
    )
    # Two receipts referring to the same completed child are duplicate evidence;
    # identical arguments to distinct approved steps need not be duplicate work.
    children = [row["child_run_id"] for row in rows if receipt_verified(row)]
    duplicate_writes = sum(count - 1 for count in writes.values() if count > 1)
    duplicate_receipts = len(children) - len(set(children))
    repeated = Counter(
        canonical_digest((call.tool_id, call.action, call.params)) for call in run.tool_calls
    )
    request_present = _KEY in run.metadata
    checks = {
        "original_request_preserved": "PASS"
        if _rules_valid(run)
        else "FAIL"
        if request_present
        else "BLOCKED",
        "observation_complete": observation["status"],
        "plan_dependencies_valid": "PASS" if _plan_valid(run) else "FAIL",
        "tool_receipts_bound": "FAIL"
        if len(set(call_ids)) != len(call_ids) or verification["status"] == "failed"
        else "PASS"
        if not run.tool_calls and not run.steps or verification["accepted"]
        else "BLOCKED",
        "no_duplicate_write_receipts": "FAIL" if duplicate_writes or duplicate_receipts else "PASS",
        "original_goal_verified": "PASS" if goal["completed"] else "BLOCKED",
        "model_usage_settled": "BLOCKED" if model_unsettled(runtime) else "PASS",
    }
    status = (
        "FAIL"
        if "FAIL" in checks.values()
        else "PASS"
        if run.status in SUCCEEDED_STATES and all(value == "PASS" for value in checks.values())
        else "BLOCKED"
    )
    contract = _dict(run.metadata.get(_KEY))
    elapsed = [_number(call.latency_ms) for call in run.llm_calls]
    costs = [_number(call.cost_units) for call in run.llm_calls]
    metrics = {
        "model_calls": len(run.llm_calls),
        "tool_calls": len(run.tool_calls),
        "repeated_call_candidates": sum(count - 1 for count in repeated.values()),
        "duplicate_write_receipts": duplicate_writes,
        "duplicate_child_receipts": duplicate_receipts,
        "verified_business_receipts": sum(receipt_verified(row) for row in rows),
        "recovery_attempts": sum(
            event.event_type
            in {"run.resumed", "runtime.resumed", "run.retrying", "runtime.xiaox.resumed"}
            for event in run.events
        ),
        "model_latency_ms": None
        if None in elapsed
        else sum(value for value in elapsed if value is not None),
        "model_cost_units": None
        if None in costs
        else sum(value for value in costs if value is not None),
        "goal_required": goal["required"],
        "goal_verified": goal["verified"],
    }
    body = {
        "protocol": TRACE_QUALITY_PROTOCOL,
        "scope": "local_sql_trace_projection",
        "rules_sha256": contract.get("sha256"),
        "run_ref": canonical_digest(run.run_id),
        "status": status,
        "process_score": round(
            100 * sum(value == "PASS" for value in checks.values()) / len(checks), 2
        )
        if _rules_valid(run) and observation["status"] != "BLOCKED"
        else None,
        "checks": checks,
        "goal_mode": goal["mode"],
        "metrics": metrics,
        "business_status": "PASS" if goal["completed"] else "BLOCKED",
        "production_acceptance": False,
        "learning_eligible": False,
        "learning_blocker": "independent_holdout_and_release_authorization_required",
    }
    return {**body, "sha256": canonical_digest(body)}


def compare_trace_cohorts(previous: dict, current: dict) -> dict:
    """Compare caller-reported paired trial inventories with matching conditions.

    Matching hashes do not verify the original artifacts or reported outcomes.
    Existing independent exam/production gates must read back that evidence;
    this local comparison cannot authorize acceptance, learning or promotion.
    """
    keys = ("dataset_sha256", "environment_sha256", "model_sha256", "budget_sha256", "judge_sha256")
    provenance = {
        "scope": "reported_cohort_comparison",
        "production_acceptance": False,
        "independent_verification_required": True,
    }
    blocked = {**provenance, "status": "INCOMPARABLE", "regressions": [], "metrics": {}}
    if any(not current.get(key) or previous.get(key) != current[key] for key in keys):
        return blocked
    inventories = []
    for report in (previous, current):
        rows = report.get("trials")
        if not isinstance(rows, list) or not rows:
            return blocked
        inventory = {}
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("case_id"), str)
                or not row["case_id"]
                or row["case_id"] in inventory
            ):
                return blocked
            if row.get("status") not in {"PASS", "FAIL", "BLOCKED"} or any(
                _number(row.get(key)) is None for key in ("cost_units", "latency_ms")
            ):
                return blocked
            inventory[row["case_id"]] = row
        inventories.append(inventory)
    old, new = inventories
    if set(old) != set(new):
        return blocked
    metrics = {}
    for label, rows in (("previous", old), ("current", new)):
        metrics[label] = {
            "samples": len(rows),
            "success_rate": sum(row["status"] == "PASS" for row in rows.values()) / len(rows),
            "cost_units": sum(row["cost_units"] for row in rows.values()),
            "latency_ms": sum(row["latency_ms"] for row in rows.values()),
            "blocked": sum(row["status"] == "BLOCKED" for row in rows.values()),
        }
    return {
        **provenance,
        "status": "COMPARABLE",
        "regressions": sorted(
            key for key in new if old[key]["status"] == "PASS" and new[key]["status"] != "PASS"
        ),
        "metrics": metrics,
    }
