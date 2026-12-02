"""Frozen observations of the existing hierarchy revision, never a second planner.

All values come from the original run before its SQL compare-and-swap. Native
model confidence is not a behavior sampling probability, and the final task
result is not causal credit for each revision.
"""

from __future__ import annotations

import copy
import math
from datetime import UTC, datetime
from typing import Any, cast

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import model_unsettled, receipt_verified
from app.domain.task_lifecycle.hierarchy import MAX_DEPTH, MAX_NODES, MAX_REVISIONS

DECISIONS_KEY = "replanning_decisions"
POLICY_KEY = "runtime_planning_policy"
CRITIC_KEY = "replanning_critic_pin"
PROTOCOL = "xcmax.replanning-decision.v1"
FEATURE_SCHEMA = "xcmax.replanning-state.v1"
STRATEGIES = ("direct", "serial", "parallel", "rolling", "defer")
REWARD_CONTRACT = {
    "version": "xcmax.business-outcome-reward.v1",
    "success": 1.0,
    "failure": 0.0,
    "unknown": None,
    "assignment": "root_outcome_context_not_per_revision_credit",
}


def _number(value: Any) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _ratio(value: float | None, denominator: float | None) -> float:
    return min(1.0, value / denominator) if value is not None and denominator else 0.0


def _accounting_settled(run: Any) -> bool:
    """Read the original model and child reservation contracts without releasing holds."""
    runtime = run.metadata.get("xiaox_runtime") or {}
    requests = runtime.get("model_requests") or {}
    calls = runtime.get("calls") or {}
    if (
        not isinstance(requests, dict)
        or not isinstance(calls, dict)
        or model_unsettled(runtime)
        or _number(run.metadata.get("reserved_cost_units", 0)) != 0
    ):
        return False
    return all(
        isinstance(request, dict) and request.get("state") in {"completed", "failed"}
        for request in requests.values()
    ) and all(
        isinstance(call, dict)
        and call.get("state") in {"completed", "failed", "cancelled", "rejected", "blocked"}
        and call.get("reservation_state") == "settled"
        and _number(call.get("reservation_units")) == 0
        and _number(call.get("accounted_cost_units")) is not None
        for call in calls.values()
    )


def _before_state(run: Any, previous: dict | None, at: str) -> dict:
    runtime = run.metadata.get("xiaox_runtime") or {}
    calls = runtime.get("calls") or {}
    nodes = (previous or {}).get("nodes") or {}
    budget = _number(run.metadata.get("ai_cost_budget_units"))
    spent = _number(run.metadata.get("ai_cost_units_total"))
    reserved = _number(run.metadata.get("reserved_cost_units"))
    active_seconds = _number(runtime.get("active_seconds"))
    active_started = _number(runtime.get("active_started_at"))
    event_time = datetime.fromisoformat(at).timestamp()
    if active_seconds is not None and active_started is not None:
        active_seconds += max(0.0, event_time - active_started)
    snapshots = {
        key: {
            "fingerprint": call.get("fingerprint"),
            "goal_node_id": call.get("goal_node_id"),
            "plan_version": call.get("hierarchy_plan_version"),
            "child_run_id": call.get("child_run_id"),
            "status": call.get("status"),
            "state": call.get("state"),
            "read_only": call.get("read_only"),
            "reservation_state": call.get("reservation_state"),
            "reservation_units": _number(call.get("reservation_units")),
            "accounted_cost_units": _number(call.get("accounted_cost_units")),
            "receipt_sha256": canonical_digest(call.get("receipt")),
            "verified": receipt_verified(call),
        }
        for key, call in sorted(calls.items())
    }
    states = [
        str((row.get("receipt") or {}).get("status") or row.get("status") or row.get("state") or "")
        for row in calls.values()
    ]
    counts = {
        "nodes": len(nodes),
        "atomic": sum(row.get("kind") == "atomic" for row in nodes.values()),
        "composite": sum(row.get("kind") == "composite" for row in nodes.values()),
        "maximum_depth": (previous or {}).get("quality", {}).get("maximum_depth", 0),
        "calls": len(calls),
        "verified_calls": sum(row["verified"] for row in snapshots.values()),
        "failed_calls": sum(state == "failed" for state in states),
        "unknown_calls": sum(state in {"unknown", "outcome_unknown"} for state in states),
        "waiting_calls": sum(
            state in {"waiting_approval", "waiting_auth", "waiting_user", "blocked"}
            for state in states
        ),
        "model_calls": len(run.llm_calls),
        "allowed_actions": len(runtime.get("allowed_actions") or []),
    }
    return {
        "plan_digest": canonical_digest(previous),
        "plan_version": (previous or {}).get("version", 0),
        "calls": snapshots,
        "calls_sha256": canonical_digest(calls),
        "counts": counts,
        "budget_units": budget,
        "spent_units": spent,
        "accounting_settled": _accounting_settled(run),
        "reserved_units": reserved,
        "active_seconds": active_seconds,
        "deadline_at": _number(runtime.get("deadline_at")),
    }


def _features(state: dict) -> list[float]:
    """Versioned structural inputs; missing accounting stays explicit in state."""
    counts = state["counts"]
    calls = max(1, counts["calls"])
    return [
        _ratio(state["plan_version"], MAX_REVISIONS),
        _ratio(counts["nodes"], MAX_NODES),
        _ratio(counts["composite"], MAX_NODES),
        _ratio(counts["atomic"], MAX_NODES),
        _ratio(counts["maximum_depth"], MAX_DEPTH),
        _ratio(counts["calls"], 1024),
        _ratio(counts["verified_calls"], calls),
        _ratio(counts["failed_calls"], calls),
        _ratio(counts["unknown_calls"], calls),
        _ratio(counts["waiting_calls"], calls),
        float(state["budget_units"] is not None and state["budget_units"] > 0),
        _ratio(state["spent_units"], state["budget_units"]),
        _ratio(state["reserved_units"], state["budget_units"]),
        _ratio(counts["allowed_actions"], 256),
        _ratio(counts["model_calls"], 1024),
        _ratio(state["active_seconds"], 3570),
    ]


def current_replanning_features(run: Any) -> list[float]:
    return _features(
        _before_state(run, run.metadata.get("runtime_hierarchy"), datetime.now(UTC).isoformat())
    )


def pin_replanning_critic(run: Any, advice: dict | None) -> None:
    """Freeze the first approved advisory model (or its absence) for this plan owner."""
    if CRITIC_KEY in run.metadata:
        validate_replanning_critic_pin(run.metadata[CRITIC_KEY])
        return
    # A legacy plan without a pin cannot adopt a new policy halfway through.
    identity = (
        None
        if run.metadata.get(DECISIONS_KEY) or not advice
        else {
            key: advice[key]
            for key in ("purpose", "feature_schema", "policy_version", "weights_sha256")
        }
    )
    body = {"protocol": "xcmax.replanning-critic-pin.v1", "identity": identity}
    pin = {**body, "sha256": canonical_digest(body)}
    validate_replanning_critic_pin(pin)
    run.metadata[CRITIC_KEY] = pin
    run.add_event("runtime.replanning_critic.pinned", data={"pin_sha256": pin["sha256"]})


def validate_replanning_critic_pin(pin: Any) -> None:
    if (
        not isinstance(pin, dict)
        or set(pin) != {"protocol", "identity", "sha256"}
        or pin["protocol"] != "xcmax.replanning-critic-pin.v1"
    ):
        raise ValueError("invalid replanning critic pin")
    identity = pin["identity"]
    if identity is not None and (
        not isinstance(identity, dict)
        or set(identity) != {"purpose", "feature_schema", "policy_version", "weights_sha256"}
        or identity["purpose"] != "replanning"
        or identity["feature_schema"] != FEATURE_SCHEMA
        or not isinstance(identity["policy_version"], str)
        or not 1 <= len(identity["policy_version"]) <= 128
        or not isinstance(identity["weights_sha256"], str)
        or len(identity["weights_sha256"]) != 64
        or any(char not in "0123456789abcdef" for char in identity["weights_sha256"])
    ):
        raise ValueError("invalid replanning critic identity")
    if pin["sha256"] != canonical_digest(
        {key: value for key, value in pin.items() if key != "sha256"}
    ):
        raise ValueError("replanning critic pin digest mismatch")


def decision_for_revision(
    run: Any,
    previous: dict | None,
    plan: dict,
    proposal: dict,
    event: Any,
    *,
    event_sequence: int | None = None,
) -> dict:
    """Build reproducible pre-commit evidence; estimates remain model assertions."""
    context = run.metadata.get("runtime_context") or {}
    task = run.metadata.get("task_context") or {}
    runtime = run.metadata.get("xiaox_runtime") or {}
    state = _before_state(run, previous, event.created_at)
    policy = run.metadata.get(POLICY_KEY) or {}
    body = {
        "protocol": PROTOCOL,
        "purpose": "replanning",
        "decision_id": canonical_digest([run.run_id, plan["version"], canonical_digest(proposal)]),
        "event_id": event.event_id,
        "event_sequence": event_sequence
        if event_sequence is not None
        else next(
            (i for i, row in enumerate(run.events, 1) if row.event_id == event.event_id),
            len(run.events) + 1,
        ),
        "created_at": event.created_at,
        "run_id": run.run_id,
        "root_run_id": plan["root_run_id"],
        "task_id": task.get("task_id") or run.run_id,
        "user_id": str(run.user_id),
        "tenant_id": str(context.get("tenant_id") or ""),
        "mod_id": str((context.get("_mod_authorization") or {}).get("mod_id") or ""),
        "goal_contract_digest": plan["goal_contract_digest"],
        "before_state": state,
        "before_state_sha256": canonical_digest(state),
        "before_plan_digest": state["plan_digest"],
        "after_plan_digest": canonical_digest(plan),
        "before_version": state["plan_version"],
        "after_version": plan["version"],
        "parent_node_id": proposal["parent_node_id"],
        "changed_node_ids": sorted(
            key
            for key, value in plan["nodes"].items()
            if value != (previous or {}).get("nodes", {}).get(key)
        ),
        "selected_strategy": proposal["strategy"],
        "action_space": list(STRATEGIES),
        "behavior_probability": None,
        "probability_basis": "native_model_sampling_probability_unavailable",
        "feature_schema": FEATURE_SCHEMA,
        "features": _features(state),
        "policy_sha256": policy.get("sha256"),
        "critic_pin_sha256": (run.metadata.get(CRITIC_KEY) or {}).get("sha256"),
        "runtime_config_sha256": canonical_digest(runtime.get("runtime_config")),
        "model_identity": copy.deepcopy(runtime.get("runtime_config") or {}),
        "authority_sha256": runtime.get("identity_digest"),
        "reward_contract": copy.deepcopy(REWARD_CONTRACT),
        "reward_rules_sha256": canonical_digest(REWARD_CONTRACT),
        "evaluation_rules_sha256": (run.metadata.get("decomposition_quality_contract") or {}).get(
            "sha256"
        ),
        "estimates": {
            "evidence_level": "MODEL_ASSERTION",
            "alternatives": copy.deepcopy(proposal.get("alternatives") or []),
        },
    }
    from app.domain.task_lifecycle.replanning_outcomes import local_contract_for_revision

    body["local_contract"] = local_contract_for_revision(run, plan, proposal, body)
    return {**body, "decision_sha256": canonical_digest(body)}


def record_replanning_decision(
    run: Any, previous: dict | None, plan: dict, proposal: dict, event: Any
) -> None:
    decisions = run.metadata.setdefault(DECISIONS_KEY, [])
    if len(decisions) >= MAX_REVISIONS:
        raise ValueError("replanning decision window exceeds the original revision budget")
    decision = decision_for_revision(run, previous, plan, proposal, event)
    decisions.append(decision)
    event.data.update(
        decision_id=decision["decision_id"], decision_sha256=decision["decision_sha256"]
    )


def preserve_replanning_evidence(run: Any, previous: Any, *, cas: bool) -> None:
    """Stale saves cannot erase learning evidence; CAS cannot rewrite its past."""
    from app.domain.task_lifecycle.replanning_outcomes import preserve_local_outcomes

    preserve_local_outcomes(run, previous, cas=cas)
    _preserve_policy(run, previous, cas=cas)
    old_pin = previous.metadata.get(CRITIC_KEY) if previous else None
    pin = run.metadata.get(CRITIC_KEY)
    if not cas:
        if old_pin is None:
            run.metadata.pop(CRITIC_KEY, None)
        else:
            run.metadata[CRITIC_KEY] = copy.deepcopy(old_pin)
    elif old_pin is not None and pin != old_pin:
        raise ValueError("inflight replanning critic pin cannot change")
    elif pin is not None:
        validate_replanning_critic_pin(pin)
        if old_pin is None:
            old_events = {event.event_id for event in previous.events} if previous else set()
            events = [
                event
                for event in run.events
                if event.event_id not in old_events
                and event.event_type == "runtime.replanning_critic.pinned"
                and event.data.get("pin_sha256") == pin["sha256"]
            ]
            if (
                previous is None
                or len(events) != 1
                or (previous.metadata.get(DECISIONS_KEY) and pin.get("identity") is not None)
            ):
                raise ValueError("replanning critic pin requires original pre-decision CAS")
    old = previous.metadata.get(DECISIONS_KEY, []) if previous else []
    incoming = run.metadata.get(DECISIONS_KEY, [])
    if not cas:
        if previous and DECISIONS_KEY in previous.metadata:
            run.metadata[DECISIONS_KEY] = copy.deepcopy(old)
        else:
            run.metadata.pop(DECISIONS_KEY, None)
        return
    if not isinstance(incoming, list) or incoming[: len(old)] != old or len(incoming) < len(old):
        raise ValueError("original replanning decisions cannot change")
    new = incoming[len(old) :]
    old_events = {event.event_id for event in previous.events} if previous else set()
    revisions = [
        event
        for event in run.events
        if event.event_type == "runtime.hierarchy.revised" and event.event_id not in old_events
    ]
    if not new:
        if revisions:
            raise ValueError("new hierarchy revision requires frozen replanning evidence")
        return
    if previous is None or len(new) != 1 or len(revisions) != 1:
        raise ValueError("replanning evidence requires one original plan CAS")
    row = new[0]
    event = next((event for event in run.events if event.event_id == row.get("event_id")), None)
    if event is None or event is not revisions[0]:
        raise ValueError("replanning decision is missing its original host event")
    expected = decision_for_revision(
        previous,
        previous.metadata.get("runtime_hierarchy"),
        run.metadata.get("runtime_hierarchy") or {},
        event.data.get("proposal") or {},
        event,
        event_sequence=next(
            i for i, item in enumerate(run.events, 1) if item.event_id == event.event_id
        ),
    )
    if row != expected or any(
        event.data.get(key) != row[key] for key in ("decision_id", "decision_sha256")
    ):
        raise ValueError("replanning before-state must match the original SQL snapshot")


def pin_planning_instructions(
    run: Any, text: str, *, source_sha: str | None, strategy_sha256: str | None
) -> str:
    """Resume with the exact original instruction bytes after a source rollout."""
    if POLICY_KEY in run.metadata:
        policy = run.metadata[POLICY_KEY]
        _validate_policy(policy)
        return cast(str, policy["instructions"])
    if (run.metadata.get("xiaox_runtime") or {}).get("thread_id"):
        raise ValueError("legacy_inflight_planning_policy_unpinned")
    body = {
        "protocol": "xcmax.planning-policy.v1",
        "instructions": text,
        "instructions_sha256": canonical_digest(text),
        "strategy_sha256": strategy_sha256,
        "source_sha": source_sha,
    }
    policy = {**body, "sha256": canonical_digest(body)}
    run.metadata[POLICY_KEY] = policy
    run.add_event("runtime.planning_policy.bound", data={"policy_sha256": policy["sha256"]})
    return text


def _validate_policy(policy: Any) -> None:
    if (
        not isinstance(policy, dict)
        or policy.get("protocol") != "xcmax.planning-policy.v1"
        or not isinstance(policy.get("instructions"), str)
    ):
        raise ValueError("invalid frozen planning instructions")
    if policy.get("instructions_sha256") != canonical_digest(policy["instructions"]) or policy.get(
        "sha256"
    ) != canonical_digest({key: value for key, value in policy.items() if key != "sha256"}):
        raise ValueError("frozen planning instructions digest mismatch")


def _preserve_policy(run: Any, previous: Any, *, cas: bool) -> None:
    old = previous.metadata.get(POLICY_KEY) if previous else None
    incoming = run.metadata.get(POLICY_KEY)
    if not cas:
        if old is not None:
            run.metadata[POLICY_KEY] = copy.deepcopy(old)
        else:
            run.metadata.pop(POLICY_KEY, None)
        return
    if old is not None:
        if old != incoming:
            raise ValueError("inflight planning policy cannot change")
        _validate_policy(old)
    elif incoming is not None:
        _validate_policy(incoming)
        prior_runtime = (previous.metadata.get("xiaox_runtime") or {}) if previous else {}
        if previous is None or prior_runtime.get("thread_id") or prior_runtime.get("calls"):
            raise ValueError("planning policy must be frozen before execution")
        old_events = {event.event_id for event in previous.events}
        matching = [
            event
            for event in run.events
            if event.event_id not in old_events
            and event.event_type == "runtime.planning_policy.bound"
            and event.data.get("policy_sha256") == incoming["sha256"]
        ]
        if len(matching) != 1:
            raise ValueError("planning policy requires the original host event")


def replanning_summary(run: Any) -> dict:
    """Disjoint accounting intervals are exposure facts, not causal strategy credit."""
    runtime = run.metadata.get("xiaox_runtime") or {}
    root_settled = _accounting_settled(run)
    total = _number(run.metadata.get("ai_cost_units_total")) if root_settled else None
    active = _number(runtime.get("active_seconds"))
    if runtime.get("active_started_at") is not None:
        active = None  # An unsettled active interval has no final duration yet.
    rows = run.metadata.get(DECISIONS_KEY) or []
    intervals = {}

    def delta(before: Any, after: Any) -> float | None:
        first, last = _number(before), _number(after)
        return last - first if first is not None and last is not None and last >= first else None

    for index, row in enumerate(rows):
        before = row.get("before_state") or {}
        following = rows[index + 1] if index + 1 < len(rows) else None
        end = following.get("before_state") if following else {}
        settled = before.get("accounting_settled") is True and (
            end.get("accounting_settled") is True if following else root_settled
        )
        sequence = following["event_sequence"] if following else len(run.events) + 1
        events = [
            {
                "event_ref": canonical_digest(event.event_id),
                "event_type": event.event_type,
                "error_code": event.data.get("error_code"),
                "evidence_level": "HOST_OBSERVATION",
            }
            for ordinal, event in enumerate(run.events, 1)
            if row["event_sequence"] < ordinal < sequence
            and event.event_type
            in {
                "tool.failed",
                "run.failed",
                "tool.permission_denied",
                "runtime.goal.verification.failed",
            }
        ]
        intervals[row["decision_id"]] = {
            "cost_units": delta(
                before.get("spent_units"), end.get("spent_units") if following else total
            )
            if settled
            else None,
            "accounting_settled": settled,
            "cost_basis": "settled_accounting_increment_not_causal_strategy_cost",
            "active_seconds": delta(
                before.get("active_seconds"), end.get("active_seconds") if following else active
            ),
            "scope": "disjoint_revision_interval",
            "from_event_id": row["event_id"],
            "to_event_id": following["event_id"] if following else None,
            "cause_evidence": events,
            "causal_effect": None,
            "credit_assignment": "independent_local_attribution_required",
        }
    first = rows[0].get("before_state", {}) if rows else {}
    return {
        "protocol": "xcmax.replanning-accounting.v1",
        "root_total_cost_units": total,
        "root_active_seconds": active,
        "before_first_revision_cost_units": _number(first.get("spent_units"))
        if first.get("accounting_settled") is True
        else None,
        "before_first_revision_active_seconds": _number(first.get("active_seconds")),
        "revision_count": len(rows),
        "root_status": run.status,
        "decisions": intervals,
        "reward": None,
    }
