"""Privacy-bounded evidence stored in the existing immutable work-order context.

The reproduction scope is the diagnostic classification, not business execution.
Only fields consumed by the existing classifier are projected into a versioned
snapshot; prompts, parameters, outputs, credentials and account names stay out.
The digest detects corruption, not authenticity: the existing SSOT owns access
and immutable incident history. Replay never loads a task or executes a tool.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

_PROTOCOL = "xcagi.agent-diagnostic-reproduction.v1"
_SCOPE = "diagnostic_classification"
_STATES = frozenset(
    [
        "queued",
        "claimed",
        "planning",
        "running",
        "retrying",
        "submitted",
        "accepted",
        "waiting_user",
        "waiting_input",
        "waiting_approval",
        "waiting_auth",
        "paused",
        "blocked",
        "unknown",
        "failed",
        "timed_out",
        "completed",
        "succeeded",
        "cancelled",
        "rejected",
        "pending",
        "reserved",
        "settled",
    ]
)
_STAGES = frozenset(
    [
        "model",
        "planning",
        "planner",
        "tool",
        "business",
        "persistence",
        "database",
        "storage",
        "goal_verification",
        "verification",
        "quality_control",
        "collaboration",
        "handoff",
        "delivery",
        "runtime",
    ]
)
_PUBLIC_CODES = frozenset(
    [
        "runtime_budget_exhausted",
        "runtime_policy_blocked",
        "permission_denied",
        "invalid_params",
        "context_window_exceeded",
        "model_request_timeout",
        "model_request_failed",
        "model_response_invalid",
        "llm_timeout",
        "rate_limited",
        "goal_verification_timeout",
        "goal_verification_unavailable",
        "goal_evidence_pending",
        "goal_evidence_conflict",
        "verification_source_unavailable",
        "database_locked",
        "sqlite_locked",
        "database_unavailable",
        "tool_timeout",
        "delivery_unavailable",
        "model_usage_unknown",
        "business_outcome_unknown",
        "outcome_unknown",
        "worker_lease_expired",
        "active_deadline_exceeded",
        "verification_lease_expired",
        "queue_overdue",
        "progress_stalled",
        "unclassified_failure",
        "child_receipt_missing",
        "dependency_contract_invalid",
        "dependency_projection_stale",
        "dependency_evidence_missing",
        "dependency_invalidated",
        "dependency_wait_stalled",
        "resource_outcome_unknown",
        "resource_wait_cycle",
    ]
)
_CONTROL_CODES = _PUBLIC_CODES | {"goal_verification_required", "runtime_failed"}
_LAYERS = frozenset(
    [
        "runtime",
        "model",
        "planning",
        "tool",
        "persistence",
        "verification",
        "collaboration",
        "delivery",
        "unknown",
    ]
)
_KINDS = (
    _PUBLIC_CODES
    | {f"{layer}_failed" for layer in _LAYERS}
    | {
        "lease_expired",
        "deadline_exceeded",
    }
)
_IDENTIFIER = re.compile(r"^(?:run|task|evt|call|step|req)_[0-9a-f]{32}$")
_HASH_REFERENCE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DEPENDENCY_KINDS = frozenset(
    {"status", "data", "artifact", "approval", "verification", "event", "resource"}
)
DEPENDENCY_RECOVERY = {
    "inspect_resource_wait_cycle": "核对原资源等待环中的调用和租约；通过原任务控制与已授权恢复入口处理，保留未知副作用和原占用。",
    "inspect_current_graph": "重新读取原任务的当前图版本，校验依赖引用、输入合同及作用域；通过原改图入口修订尚未执行的节点。",
    "refresh_dependency_decisions": "通过原任务恢复入口重新读取当前图和原始回执，重新判定等待节点；保留既有派发身份。",
    "reconcile_original_receipt": "按原调用身份查询并核对业务结果与原始回执；在结果明确前保留占用，不重放未知副作用。",
    "restore_invalidated_evidence": "核对失效来源及受影响产物；使用原核验、恢复或已授权的补偿流程处理，再重新判定下游。",
    "inspect_waiting_evidence": "核对所列等待类型的责任方、原始审批或业务回执以及超时设置；取得有效证据后由原调度器恢复。",
}


def diagnostic_digest(value: Any) -> str:
    """Keep the existing work-order digest and deduplication encoding stable."""
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _reference(value: Any) -> str:
    text = str(value or "")
    if not text or _IDENTIFIER.fullmatch(text) or _HASH_REFERENCE.fullmatch(text):
        return text
    return f"sha256:{diagnostic_digest(text)}"


def _revision(value: Any) -> str | None:
    text = str(value or "")
    return text if re.fullmatch(r"[0-9a-f]{40}", text) else None


def _clock(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            value = (
                parsed.replace(tzinfo=UTC).timestamp()
                if parsed.tzinfo is None
                else parsed.timestamp()
            )
        result = float(value)
        return result if math.isfinite(result) and result > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("diagnostic clock or threshold is not finite")
    return float(value)


def _enum(value: Any, allowed: frozenset[str]) -> str:
    text = str(value or "")
    return text if not text or text in allowed else "unrecognized"


def _code(value: Any) -> str:
    text = str(value or "")
    return text if not text or text in _CONTROL_CODES else "unclassified_failure"


def _model_states(runtime: dict[str, Any]) -> dict[str, Any]:
    return {
        "reconciliation_required": bool(runtime.get("model_reconciliation_required")),
        "request_states": sorted(
            {
                _enum(request.get("state"), _STATES)
                for request in _dict(runtime.get("model_requests")).values()
                if isinstance(request, dict)
            }
        ),
    }


def _safe_dependencies(value: dict[str, Any]) -> dict[str, Any]:
    """The replay schema contains identities and states, never condition keys/data."""
    return {
        "plan_ref": _reference(value.get("plan_ref")),
        "revision": value.get("revision") if type(value.get("revision")) is int else 0,
        "plan_sha256": str(value.get("plan_sha256") or "")
        if re.fullmatch(r"[0-9a-f]{64}", str(value.get("plan_sha256") or ""))
        else "",
        "graph_state": _enum(value.get("graph_state"), frozenset({"valid", "invalid", "missing"})),
        "projection_state": _enum(
            value.get("projection_state"), frozenset({"current", "stale", "missing"})
        ),
        "projection_at": _clock(value.get("projection_at")),
        "waiting": value.get("waiting") is True,
        **(
            {"resource_wait": _safe_resource_wait(_dict(value.get("resource_wait")))}
            if "resource_wait" in value
            else {}
        ),
        "future_wake_at": _clock(value.get("future_wake_at")),
        "wait_kinds": sorted(
            {_enum(kind, _DEPENDENCY_KINDS) for kind in value.get("wait_kinds") or []}
        ),
        **{
            key: sorted({_reference(ref) for ref in value.get(key) or []})
            for key in (
                "waiting_node_refs",
                "missing_receipt_refs",
                "invalidated_node_refs",
                "invalid_node_refs",
            )
        },
        "resources": sorted(
            [
                {
                    "call_ref": _reference(row.get("call_ref")),
                    "lease_until": _clock(row.get("lease_until")),
                    "outcome_unknown": row.get("outcome_unknown") is True,
                    "source": _enum(
                        row.get("source"), frozenset({"original_call", "admission_observation"})
                    ),
                }
                for row in value.get("resources") or []
                if isinstance(row, dict)
            ],
            key=lambda row: (row["source"], row["call_ref"], row["lease_until"] or 0),
        ),
    }


def _time_condition(condition: dict[str, Any]) -> float | None:
    """A positive time-only expression has a deterministic earliest wake time."""
    if condition.get("kind") == "event" and str(condition.get("key") or "").startswith("after:"):
        return _clock(condition["key"][6:])
    for operator in ("all", "any", "at_least"):
        if operator not in condition:
            continue
        children = condition[operator]
        count = (
            children["count"]
            if operator == "at_least"
            else 1
            if operator == "any"
            else len(children)
        )
        children = children["of"] if operator == "at_least" else children
        times = [_time_condition(child) for child in children]
        if times and all(value is not None for value in times):
            return sorted(value for value in times if value is not None)[count - 1]
    return None


def _safe_resource_wait(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "cycle_refs": [_reference(ref) for ref in value.get("cycle_refs") or []],
        "observed_run_refs": sorted(
            {_reference(ref) for ref in value.get("observed_run_refs") or []}
        ),
        "truncated": value.get("truncated") is True,
        "unavailable": value.get("unavailable") is True,
    }


def trusted_resource_wait(run: Any) -> dict[str, Any] | None:
    """Require the original latest, non-executed admission receipt and event."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.result_verification import latest_step_call
    from app.domain.task_lifecycle.results import execution_result_outcome_unknown

    wait = _dict(run.metadata.get("resource_wait"))
    step = next(
        (
            item
            for item in run.steps
            if (item.step_id, item.node_id) == (wait.get("step_id"), wait.get("node_id"))
        ),
        None,
    )
    if run.status != "blocked" or step is None or step.status != "pending":
        return None
    call = latest_step_call(run, step)
    if (
        call is None
        or call.call_id != wait.get("call_id")
        or call.status != "failed"
        or not call.finished_at
        or (call.node_id, call.tool_id, call.action, call.params)
        != (step.node_id, step.tool_id, step.action, step.params)
        or step.output != call.output
        or call.output.get("success") is not False
        or call.output.get("error_code") != "dependency_resource_wait"
        or call.output.get("execution_state") != "not_executed"
        or _dict(call.output.get("execution")) != {"outcome": "not_executed", "committed": False}
        or execution_result_outcome_unknown(call.output, include_execution=True)
        or call.metadata.get("verification_output_sha256") != canonical_hash(call.output)
        or not any(
            event.event_type == "resource.waiting"
            and all(
                event.data.get(key) == wait.get(key) for key in ("step_id", "node_id", "call_id")
            )
            for event in reversed(run.events)
        )
    ):
        return None
    return wait


def observe_resource_wait_cycle(
    repository: Any,
    run: Any,
    *,
    snapshot: list[Any] | None = None,
    now: datetime | None = None,
    limit: int = 64,
) -> dict[str, Any]:
    """Re-read bounded same-scope wait edges; a partial view never proves no deadlock.

    Admission's original snapshot is shared with the scanner transaction. Cached
    blocker arrays do not establish edges, anonymous contention never discloses
    another account, and no lease or call is changed by this observation.
    """
    from app.application.agent_orchestrator.resource_claims import (
        read_resource_snapshot,
        resource_wait_ready,
    )
    from app.application.workflow.resource_policy import _resource_scope, resource_wait_cycle
    from app.utils.operational_errors import BOUNDARY_ERRORS

    result: dict[str, Any] = {
        "cycle_refs": [],
        "observed_run_refs": [],
        "truncated": False,
        "unavailable": False,
        "blockers": [],
    }
    scope = _resource_scope(run)
    if not all(scope[:2]):
        result["unavailable"] = True
        return result
    try:
        runs = read_resource_snapshot(repository, run) if snapshot is None else snapshot
        indexed = {item.run_id: item for item in runs}
        original = indexed.get(run.run_id)
        if original is None or _resource_scope(original) != scope:
            result["unavailable"] = True
            return result
        pending, discovered = [run.run_id], {run.run_id}
        edges: dict[str, set[str]] = {}
        maximum = max(1, min(int(limit), 64))
        while pending:
            identity = pending.pop()
            current = indexed[identity]
            if trusted_resource_wait(current) is None:
                continue
            observed = resource_wait_ready(repository, current, snapshot=runs, now=now)
            blockers = observed["blockers"]
            if identity == run.run_id:
                result["blockers"] = blockers
            edges[identity] = set()
            for blocker in blockers:
                target = str(blocker.get("run_id") or "")
                if target not in indexed or _resource_scope(indexed[target]) != scope:
                    result["unavailable"] = True
                    continue
                if target not in discovered:
                    if len(discovered) >= maximum:
                        result["truncated"] = True
                        continue
                    discovered.add(target)
                    pending.append(target)
                edges[identity].add(target)
        result["cycle_refs"] = resource_wait_cycle(edges)
        result["observed_run_refs"] = sorted(edges)
    except BOUNDARY_ERRORS:
        result["unavailable"] = True
    return result


def dependency_observation(
    run: Any, *, resource_observation: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Project original SQL facts without querying a business tool or changing a run."""
    if isinstance(run, SimpleNamespace) and hasattr(run, "_diagnostic_dependencies"):
        return _safe_dependencies(run._diagnostic_dependencies)
    metadata = run.metadata
    raw = metadata.get("plan")
    if (
        not raw
        and not metadata.get("resource_wait")
        and not any(call.metadata.get("resource_claim") for call in run.tool_calls)
    ):
        return None
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.resource_claims import _settled
    from app.application.workflow.dependency_contracts import node_dependency_sources
    from app.application.workflow.workflow_types import (
        plan_fingerprint,
        plan_from_dict,
        validate_plan_graph,
    )
    from app.domain.task_lifecycle.results import execution_result_outcome_unknown

    value: dict[str, Any] = {
        "plan_ref": _dict(raw).get("plan_id"),
        "revision": _dict(raw).get("revision"),
        "graph_state": "missing",
        "projection_state": "missing",
        "waiting": bool(metadata.get("dependency_wait")),
        "resources": [],
        "resource_wait": _safe_resource_wait(resource_observation or {}),
    }
    try:
        plan = plan_from_dict(raw)
        if plan and validate_plan_graph(plan):
            raise ValueError("invalid graph")
    except (AttributeError, KeyError, TypeError, ValueError):
        plan, value["graph_state"] = None, "invalid"
    if plan is not None:
        value.update(
            plan_ref=plan.plan_id,
            revision=plan.revision,
            plan_sha256=plan_fingerprint(plan),
            graph_state="valid",
        )
        projection = next(
            (
                event
                for event in reversed(run.events)
                if event.event_type == "workflow.dependencies"
            ),
            None,
        )
        decisions = {}
        if projection is not None:
            value["projection_at"] = projection.created_at
            current = (
                projection.data.get("plan_id"),
                projection.data.get("revision"),
                projection.data.get("plan_sha256"),
            ) == (plan.plan_id, plan.revision, value["plan_sha256"])
            observed_states = {
                row.get("node_id"): row.get("status")
                for row in projection.data.get("nodes") or []
                if isinstance(row, dict)
            }
            live_states = {step.node_id: step.status for step in run.steps}
            current = current and all(
                observed_states.get(node.node_id) == live_states.get(node.node_id, "pending")
                for node in plan.nodes
            )
            value["projection_state"] = "current" if current else "stale"
            decisions = _dict(projection.data.get("decisions")) if current else {}
        steps = {step.node_id: step for step in run.steps}
        pending = {
            node.node_id
            for node in plan.nodes
            if getattr(steps.get(node.node_id), "status", "pending")
            not in {"completed", "skipped", "failed", "cancelled"}
        }
        waiting = {
            node_id
            for node_id in pending
            if _dict(decisions.get(node_id)).get("state") in {"waiting", "blocked", "invalid"}
        }
        value["waiting_node_refs"] = waiting
        value["invalid_node_refs"] = {
            node_id for node_id in waiting if decisions[node_id].get("state") == "invalid"
        }
        frontier = [
            node
            for node in plan.nodes
            if node.node_id in waiting and not (node_dependency_sources(node) & pending)
        ]
        wake_times = [
            _time_condition(node.condition)
            if getattr(steps.get(node.node_id), "status", "pending") in {"pending", "blocked"}
            else None
            for node in frontier
        ]
        value["future_wake_at"] = (
            min(value for value in wake_times if value is not None)
            if wake_times and all(item is not None for item in wake_times)
            else None
        )
        leaves = [node.condition for node in frontier]
        kinds = set()
        while leaves:
            condition = leaves.pop()
            if isinstance(condition, list):
                leaves.extend(condition)
            elif isinstance(condition, dict):
                if condition.get("kind") in _DEPENDENCY_KINDS:
                    kinds.add(condition["kind"])
                leaves.extend(condition[key] for key in ("all", "any", "not") if key in condition)
                if "at_least" in condition:
                    leaves.append(condition["at_least"]["of"])
        value["wait_kinds"] = kinds
        calls = {call.step_id: call for call in run.tool_calls}
        required = {
            source
            for node in plan.nodes
            if node.node_id in waiting
            for source in node_dependency_sources(node)
        }
        value["missing_receipt_refs"] = {
            source
            for source in required
            if source in steps
            and steps[source].status == "completed"
            and (
                not (call := calls.get(steps[source].step_id))
                or call.node_id != source
                or not call.finished_at
                or call.metadata.get("verification_output_sha256") != canonical_hash(call.output)
            )
        }
        invalidated = {
            node_id
            for record in metadata.get("dependency_invalidations") or []
            if isinstance(record, dict) and record.get("status") == "invalid"
            for node_id in record.get("affected_node_ids") or []
        }
        if invalidated:
            from app.application.agent_orchestrator.plan_revision import affected_node_ids

            value["invalidated_node_refs"] = affected_node_ids(
                plan, invalidated & {node.node_id for node in plan.nodes}
            )
    for call in run.tool_calls:
        claim = _dict(call.metadata.get("resource_claim"))
        if claim and not _settled(run, call, claim):
            value["resources"].append(
                {
                    "call_ref": call.call_id,
                    "lease_until": claim.get("expires_at"),
                    "outcome_unknown": execution_result_outcome_unknown(
                        call.output, include_execution=True
                    ),
                    "source": "original_call",
                }
            )
    if trusted_resource_wait(run) is not None:
        value["waiting"] = True
    for blocker in (resource_observation or {}).get("blockers") or []:
        if isinstance(blocker, dict):
            value["resources"].append(
                {
                    "call_ref": blocker.get("call_id"),
                    "outcome_unknown": blocker.get("code") == "resource_reconciliation_required",
                    "source": "admission_observation",
                }
            )
    return _safe_dependencies(value)


def _inputs(
    run, execution, *, now, stale_after_seconds, missing_child_refs, resource_observation=None
):
    metadata = run.metadata
    runtime = _dict(metadata.get("xiaox_runtime"))
    result = _dict(run.final_output.get("xiaox_result")) or run.final_output
    children = list(_dict(metadata.get("child_results")).values())
    children += list(_dict(runtime.get("calls")).values())
    checks = {
        (
            _enum(call.status, _STATES),
            _enum(_dict(call.metadata.get("verification")).get("status"), _STATES),
        )
        for call in run.tool_calls
    }
    dependencies = dependency_observation(run, resource_observation=resource_observation)
    return {
        "now": _number(now),
        "stale_after_seconds": _number(stale_after_seconds),
        "missing_child_refs": sorted({_reference(value) for value in missing_child_refs}),
        "run": {
            **({"dependencies": dependencies} if dependencies is not None else {}),
            "status": _enum(run.status, _STATES),
            "created_at": _clock(run.created_at),
            "updated_at": _clock(run.updated_at),
            "failure_stage": _enum(metadata.get("runtime_failure_stage"), _STAGES),
            "failure_kind": _code(metadata.get("runtime_failure_kind")),
            "goal_error_code": _code(
                _dict(metadata.get("runtime_goal_verification")).get("error_code")
            ),
            "result": {
                "ok": bool(result.get("ok")),
                "execution_state": _enum(result.get("execution_state"), _STATES),
                "exit_status": _code(result.get("exit_status")),
                "error_code": _code(result.get("error_code")),
            },
            "xiaox": {
                "coordinator_active": runtime.get("coordinator_active") is True,
                "waiting_input": bool(runtime.get("waiting_input")),
                "deadline_at": _clock(runtime.get("deadline_at")),
                **_model_states(runtime),
            },
            "codex": _model_states(_dict(metadata.get("codex_runtime"))),
            "child_states": sorted(
                {
                    _enum(str(child.get("status") or child.get("state")), _STATES)
                    for child in children
                    if isinstance(child, dict)
                }
            ),
            "tool_verification_states": [
                {"status": status, "verification_status": verification}
                for status, verification in sorted(checks)
            ],
            "verification_lease_until": _clock(
                _dict(metadata.get("verification_recovery")).get("lease_until")
            ),
        },
        "execution": None
        if execution is None
        else {
            "state": _enum(execution.state, _STATES),
            **{
                key: _clock(getattr(execution, key, None))
                for key in ("heartbeat_at", "lease_expires_at", "available_at")
            },
        },
    }


def _restore(inputs):
    """Anonymous, inert views of the classifier's existing input shapes."""
    saved = inputs["run"]
    runtimes = {
        key: {
            "model_reconciliation_required": saved[key]["reconciliation_required"],
            "model_requests": {
                str(index): {"state": state}
                for index, state in enumerate(saved[key]["request_states"])
            },
        }
        for key in ("xiaox", "codex")
    }
    runtimes["xiaox"].update(
        {key: saved["xiaox"][key] for key in ("coordinator_active", "waiting_input", "deadline_at")}
    )
    run = SimpleNamespace(
        status=saved["status"],
        created_at=saved["created_at"],
        updated_at=saved["updated_at"],
        final_output=saved["result"],
        metadata={
            "xiaox_runtime": runtimes["xiaox"],
            "codex_runtime": runtimes["codex"],
            "runtime_failure_stage": saved["failure_stage"],
            "runtime_failure_kind": saved["failure_kind"],
            "runtime_goal_verification": {"error_code": saved["goal_error_code"]},
            "verification_recovery": {"lease_until": saved["verification_lease_until"]},
            "child_results": {
                str(index): {"state": state} for index, state in enumerate(saved["child_states"])
            },
        },
        tool_calls=[
            SimpleNamespace(
                status=check["status"],
                metadata={"verification": {"status": check["verification_status"]}},
            )
            for check in saved["tool_verification_states"]
        ],
    )
    execution = None if inputs["execution"] is None else SimpleNamespace(**inputs["execution"])
    if "dependencies" in saved:
        run._diagnostic_dependencies = saved["dependencies"]
    return run, execution


def _finding(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if value["layer"] not in _LAYERS or value["kind"] not in _KINDS:
        raise ValueError("diagnostic finding is outside the public schema")
    safe = {
        "layer": value["layer"],
        "kind": value["kind"],
        "code": value["code"] if value["code"] in _PUBLIC_CODES else "unclassified_failure",
    }
    if "missing_child_refs" in value:
        safe["missing_child_refs"] = sorted(
            {_reference(ref) for ref in value["missing_child_refs"]}
        )
    if "dependency" in value:
        safe["dependency"] = _safe_dependencies(value["dependency"])
        safe["recovery"] = [
            {"code": item["code"], "guidance": DEPENDENCY_RECOVERY[item["code"]]}
            for item in value.get("recovery") or []
            if isinstance(item, dict) and item.get("code") in DEPENDENCY_RECOVERY
        ]
    return safe


def build_reproduction(
    run,
    execution=None,
    *,
    now,
    stale_after_seconds=300.0,
    missing_child_refs=(),
    resource_observation=None,
):
    """Freeze only the allowlisted classifier input; unknown error prose is lost."""
    from app.application.agent_orchestrator.run_diagnostics import diagnose_run

    inputs = _inputs(
        run,
        execution,
        now=now,
        stale_after_seconds=stale_after_seconds,
        missing_child_refs=missing_child_refs,
        resource_observation=resource_observation,
    )
    expected = _finding(
        diagnose_run(
            run,
            execution,
            now=now,
            stale_after_seconds=stale_after_seconds,
            missing_child_refs=missing_child_refs,
            resource_observation=resource_observation,
        )
    )
    snapshot = {"protocol": _PROTOCOL, "scope": _SCOPE, "inputs": inputs, "expected": expected}
    snapshot["sha256"] = diagnostic_digest(snapshot)
    # A new classifier dependency must be explicitly added to this projection;
    # never publish evidence which cannot reproduce the observed public result.
    replay_reproduction(snapshot)
    return snapshot


def replay_reproduction(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Verify a frozen v1 snapshot and run the existing classifier without I/O."""
    from app.application.agent_orchestrator.run_diagnostics import diagnose_run

    try:
        if (
            not isinstance(snapshot, dict)
            or set(snapshot) != {"protocol", "scope", "inputs", "expected", "sha256"}
            or snapshot["protocol"] != _PROTOCOL
            or snapshot["scope"] != _SCOPE
            or not isinstance(snapshot["sha256"], str)
        ):
            raise ValueError("unsupported diagnostic reproduction schema")
        body = {key: value for key, value in snapshot.items() if key != "sha256"}
        if not hmac.compare_digest(diagnostic_digest(body), snapshot["sha256"]):
            raise ValueError("diagnostic reproduction digest mismatch")
        inputs = snapshot["inputs"]
        run, execution = _restore(inputs)
        now = _number(inputs["now"])
        stale_after_seconds = _number(inputs["stale_after_seconds"])
        missing_child_refs = tuple(inputs["missing_child_refs"])
        options = {
            "now": now,
            "stale_after_seconds": stale_after_seconds,
            "missing_child_refs": missing_child_refs,
        }
        if diagnostic_digest(_inputs(run, execution, **options)) != diagnostic_digest(inputs):
            raise ValueError("diagnostic reproduction contains noncanonical or private fields")
        result = _finding(
            diagnose_run(
                run,
                execution,
                now=now,
                stale_after_seconds=stale_after_seconds,
                missing_child_refs=missing_child_refs,
            )
        )
        if diagnostic_digest(result) != diagnostic_digest(snapshot["expected"]):
            raise ValueError("diagnostic reproduction no longer matches its recorded finding")
        return result
    except (AttributeError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("invalid diagnostic reproduction snapshot") from exc


def build_diagnostic_evidence(
    run,
    execution,
    finding,
    *,
    now,
    observer_sha,
    payload_sha,
    stale_after_seconds=300.0,
    missing_child_refs=(),
    resource_observation=None,
):
    from app.application.agent_orchestrator.task_context import ensure_run_trace

    context = _dict(run.metadata.get("task_context"))
    source_event = next(
        (
            event
            for event in reversed(run.events)
            if _revision(event.data.get("source_sha"))
            and event.event_type
            in {"run.started", "runtime.started", "runtime.xiaox.started", "run.observed"}
        ),
        None,
    )
    source = source_event.data["source_sha"] if source_event else None
    persistence = next(
        (event for event in reversed(run.events) if event.event_type == "run.state_changed"), None
    )
    reproduction = build_reproduction(
        run,
        execution,
        now=now,
        stale_after_seconds=stale_after_seconds,
        missing_child_refs=missing_child_refs or finding.get("missing_child_refs", ()),
        resource_observation=resource_observation,
    )
    if _finding(finding) != reproduction["expected"]:
        raise ValueError("diagnostic finding changed before evidence capture")
    safe = {
        "protocol": "xcagi.agent-diagnostic.v1",
        "observed_at": datetime.fromtimestamp(now, UTC).isoformat(),
        "observer_source_sha": _revision(observer_sha),
        "execution_source_sha": _revision(source),
        "execution_source_status": "recorded" if source else "unavailable",
        "execution_source_event_id": _reference(source_event.event_id) if source_event else None,
        "persistence_source_sha": _revision(persistence.data.get("source_sha"))
        if persistence
        else None,
        "run_id": _reference(run.run_id),
        "task_id": _reference(context.get("task_id") or run.run_id),
        "scope_sha256": diagnostic_digest((tenant_id_of_run(run), run.user_id, mod_id_of_run(run))),
        "trace_id": ensure_run_trace(run, live=False)["trace_id"],
        "run_status": _enum(run.status, _STATES),
        **_finding(finding),
        "reported_code_sha256": diagnostic_digest(finding["code"]),
        "source_payload_sha256": payload_sha,
        "source_payload_retained": False,
        "source_event_ids": [_reference(event.event_id) for event in run.events[-12:]],
        "missing_child_refs": [
            _reference(value) for value in finding.get("missing_child_refs", ())
        ],
        "created_at": _clock(run.created_at),
        "updated_at": _clock(run.updated_at),
        "execution": {
            key: _clock(getattr(execution, key, None))
            for key in ("heartbeat_at", "lease_expires_at", "available_at")
        },
        "business_replay_allowed": False,
        "reproduction": reproduction,
        "diagnosis": "suspected"
        if finding["kind"]
        in {
            "progress_stalled",
            "queue_overdue",
            "lease_expired",
            "deadline_exceeded",
            "child_receipt_missing",
            "dependency_projection_stale",
            "dependency_evidence_missing",
            "dependency_wait_stalled",
            "resource_outcome_unknown",
            "resource_wait_cycle",
        }
        else "reported_failure",
    }
    safe["execution"]["state"] = _enum(execution.state, _STATES) if execution is not None else None
    return safe
