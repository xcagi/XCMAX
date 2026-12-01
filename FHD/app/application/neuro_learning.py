"""Read committed Agent evidence into NeuroBus learning; never execute a task."""

from __future__ import annotations

import hashlib
import json
import logging
<<<<<<< HEAD
=======
import math
>>>>>>> origin/codex/rp10-replanning-evolution-20261130
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Float, cast, exists, func, select, update

from app.application.replanning_experience import _record_replanning_outcomes, _replanning_decisions
from app.db.models.agent import AgentRunRecord
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES, SUCCEEDED_STATES
from app.infrastructure.neuro_learning import (
    ASSIGNMENT_MODULE,
    SOURCE_MODULE,
    LearningStore,
    canonical,
    digest,
    get_learning_store,
    insert_once,
    logged_propensity,
    scope_for,
    validate_run_source,
)
<<<<<<< HEAD
from app.utils.operational_errors import RECOVERABLE_ERRORS
=======
from app.infrastructure.neuro_learning import source_object as _object

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _run_source_adapter():
    from pydantic import TypeAdapter

    from app.application.agent_orchestrator.run_models import AgentRun

    return TypeAdapter(AgentRun)
>>>>>>> origin/codex/rp10-replanning-evolution-20261130


def _source_key(record: AgentRunRecord) -> str:
    return record.run_id


class _SourceTaskIdentityError(ValueError):
    pass


def _source_task_context(run) -> dict[str, Any]:
    """Learning may use only the task identity frozen on its exact SQL source."""
    task = run.metadata.get("task_context")
    if not isinstance(task, dict) or any(
        not isinstance(task.get(key), str) or not task[key].strip()
        for key in ("task_id", "root_run_id")
    ):
        raise _SourceTaskIdentityError("source_task_identity_unavailable")
    return dict(task)


def _decomposition_kind(report: dict[str, Any], *, verified: bool, failed: bool) -> str:
    observed = bool(
        verified
        and report.get("status") != "FAIL"
        and (
            report.get("plan_history_status") == "PASS"
            or report.get("sdk_plan_observations", {}).get("status") == "PASS"
        )
        and report.get("rules_status") == "PASS"
        and all(
            report.get("dimensions", {}).get(key, {}).get("status") == "PASS"
            for key in ("goal_coverage", "business_correctness")
        )
        and report.get("vetoes")
        and all(value == "PASS" for value in report["vetoes"].values())
    )
    return (
        "success_pattern"
        if observed
        else "failure_pattern"
        if failed and report.get("status") == "FAIL"
        else "diagnostic"
    )


def _native_business_verified(quality: dict[str, Any]) -> bool:
    """Semantic inference may pass; missing original obligations or vetoes may not."""
    decomposition = quality.get("decomposition_quality") or {}
    return bool(
        quality.get("status") == "PASS"
        and quality.get("metrics", {}).get("verified_business_receipts", 0) > 0
        and all(
            decomposition.get("dimensions", {}).get(key, {}).get("status") == "PASS"
            for key in ("goal_coverage", "business_correctness")
        )
        and decomposition.get("frozen_obligation_coverage", {}).get("status") == "PASS"
        and all(
            decomposition.get("vetoes", {}).get(key) == "PASS"
            for key in (
                "permission_violation",
                "false_completion",
                "duplicate_business_side_effect",
                "critical_goal_omission",
            )
        )
    )


def pin_routing_release(
    *, identity: dict[str, Any], release: dict[str, Any]
) -> dict[str, Any] | None:
    """Freeze one cohort and release for the authoritative SQL task root.

    A pin preserves an in-flight decision; it never grants release authority.
    The router must still recheck current artifact permissions on every use.
    """
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    if not identity.get("run_id") or not identity.get("user_id"):
        return None
    scope = scope_for(identity)
    store = get_learning_store()
    with store.transaction() as db:
        record = db.scalar(
            select(AgentRunRecord).where(
                AgentRunRecord.run_id == identity["run_id"],
                AgentRunRecord.user_id == identity["user_id"],
            )
        )
        run = _record_to_run(record) if record is not None else None
        if (
            run is None
            or run.status not in {"queued", "running"}
            or (tenant_id_of_run(run), mod_id_of_run(run))
            != (str(identity.get("tenant_id") or ""), str(identity.get("mod_id") or ""))
        ):
            return None
        try:
            root = _source_task_context(run)["root_run_id"]
        except _SourceTaskIdentityError:
            return None
        key = (ASSIGNMENT_MODULE, scope, root)
        pinned = db.get(TaskLifecycleRecord, key)
        if pinned is not None:
            return json.loads(pinned.body_json)
        policy = release.get("pinned_policy")
        if (
            not isinstance(policy, dict)
            or not isinstance(policy.get("policy_version"), str)
            or not policy["policy_version"]
            or not isinstance(policy.get("weights_sha256"), str)
            or len(policy["weights_sha256"]) != 64
            or any(char not in "0123456789abcdef" for char in policy["weights_sha256"])
        ):
            return None
        ratio = release.get("canary_ratio", 0.0)
        if (
            isinstance(ratio, bool)
            or not isinstance(ratio, (int, float))
            or not math.isfinite(ratio)
            or not 0 <= ratio <= 1
        ):
            return None
        assignment_id = digest([scope, root])
        cohort = int(assignment_id[:13], 16) / 16**13
        frozen = {
            key: release.get(key)
            for key in (
                "mode",
                "canary_ratio",
                "release_epoch",
                "active_policy",
                "previous_policy",
                "pinned_policy",
            )
        }
        body = {
            "root_run_id": root,
            "assignment_id": assignment_id,
            "cohort_value": cohort,
            "release": frozen,
            "assignment_probability": float(ratio),
            "assigned_to_policy": release.get("mode") != "shadow" and cohort < ratio,
        }
        insert_once(
            db,
            TaskLifecycleRecord,
            {
                "module": ASSIGNMENT_MODULE,
                "tenant_id": scope,
                "task_id": root,
                "body_json": canonical(body),
            },
        )
        pinned = db.get(TaskLifecycleRecord, key)
        return json.loads(pinned.body_json) if pinned is not None else None


def revoke_learning_evidence(
    *, identity: dict[str, Any], event_id: str, reason: str
) -> dict[str, Any]:
    """Withdraw an owner's exact learning receipt and its derived use, with audit lineage."""
    if not identity.get("user_id") or not event_id or not reason.strip():
        return {"ok": False, "reason": "revocation_identity_or_reason_missing"}
    store = get_learning_store()
    scope = scope_for(identity)
    receipts = store.refresh_samples(scope, [{"event_id": event_id}])
    if not receipts or receipts[0].get("extra", {}).get("user_id") != str(identity["user_id"]):
        return {"ok": False, "reason": "source_not_found"}
    inserted = store.revoke(scope, event_id, reason=reason)
    return {"ok": True, "event_id": event_id, "revoked": True, "inserted": inserted}


def revalidate_learning_sample(row: dict[str, Any], *, store: LearningStore) -> bool:
    """Re-read native rewards before using a persisted training/evaluation window.

    A consumer checkpoint is not an attestation. Retain the original SQL event
    and payload identity, then rebuild the inventory from its original model
    ledger and recompute independent result verification without any execution.
    """
    from app.application.agent_orchestrator.run_trace_quality import grade_trace
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.agent_runtime.goal_admission import require_goal_inventory
    from app.domain.task_lifecycle.agent_runtime_contract import AgentRuntimeContractError
    from app.domain.task_lifecycle.results import execution_result_error

    def verify_source(record: AgentRunRecord) -> bool:
        extra = row["extra"]
        run = _validated_source(record)
        if (
            run is None
            or run.user_id != extra.get("user_id")
            or (tenant_id_of_run(run), mod_id_of_run(run))
            != (extra.get("tenant_id"), extra.get("mod_id"))
            or scope_for(extra) != row.get("scope")
        ):
            return False
        try:
            task = _source_task_context(run)
        except _SourceTaskIdentityError:
            return False
        if any(task[key] != extra.get(key) for key in ("task_id", "root_run_id")):
            return False
        if run.intent != "xiaox.runtime":
            return "trace_quality_status" not in extra
        try:
            require_goal_inventory(run)
        except AgentRuntimeContractError:
            return False
        # Do not catch programming errors in the grader as invalid source data.
        quality = grade_trace(run)
        return bool(
            run.status in SUCCEEDED_STATES
            and not execution_result_error(run.final_output)
            and row.get("success") is True
            and row.get("reward") == 1.0
            and _native_business_verified(quality)
            and quality["sha256"] == extra.get("trace_quality_sha256")
        )

    return store.validate_sample_source(row, verify_source=verify_source)


def record_routing_decision_for_run(
    *,
    identity: dict[str, Any],
    text: str,
    processor: str,
    features: list[float],
    policy: dict[str, Any],
) -> dict[str, Any] | None:
    """Freeze a real router choice only for an already authorized original run.

    The caller owns routing; this function does not add a routing round to Codex.
    Completed task outcomes cannot retroactively manufacture their decisions.
    """
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    if (
        not identity.get("run_id")
        or not identity.get("user_id")
        or not policy.get("policy_version")
        or logged_propensity({"action": processor, "extra": policy}) is None
    ):
        return None
    store = get_learning_store()
    with store.transaction() as db:
        record = db.scalar(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.run_id == identity["run_id"],
                AgentRunRecord.user_id == identity["user_id"],
            )
            .with_for_update()
        )
        run = _record_to_run(record) if record is not None else None
        if (
            run is None
            or run.status not in {"queued", "running"}
            or run.message != text
            or (tenant_id_of_run(run), mod_id_of_run(run))
            != (str(identity.get("tenant_id") or ""), str(identity.get("mod_id") or ""))
        ):
            return None
        try:
            task = _source_task_context(run)
        except _SourceTaskIdentityError:
            return None
        return store.append(
            {
                "trace_id": run.run_id,
                "features": features,
                "action": processor,
                "outcome": "routing_decision",
                "extra": {
                    "source": "cognitive_router_decision",
                    "run_id": run.run_id,
                    "root_run_id": task["root_run_id"],
                    "user_id": run.user_id,
                    "tenant_id": tenant_id_of_run(run),
                    "mod_id": mod_id_of_run(run),
                    "input_sha256": digest(text),
                    "policy_version": policy["policy_version"],
                    "weights_sha256": policy.get("weights_sha256"),
                    "behavior_probabilities": policy.get("behavior_probabilities"),
                    "assignment_probability": policy.get("assignment_probability", 1.0),
                    "assignment_id": policy.get("assignment_id"),
                    "cohort_value": policy.get("cohort_value"),
                    "release_epoch": policy.get("release_epoch", ""),
                },
            },
            session=db,
            decision_bound=True,
        )


def _independent_run_outcome(run) -> dict[str, Any]:
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.agent_orchestrator.task_models import (
        mod_id_of_run,
        task_from_run,
        tenant_id_of_run,
    )
    from app.application.agent_orchestrator.trace_observation import (
        grade_decomposition,
        grade_trace,
    )
    from app.domain.task_lifecycle.results import (
        execution_result_error,
        verification_supports_business_completion,
    )
    from app.infrastructure.xiaox.receipts import _failed_execution_receipt

    for call in run.tool_calls:
        _object(call.metadata.get("verification_contract"))
        _object(call.metadata.get("verification"))
    report = summarize_verification(run)
    quality = grade_trace(run) if run.intent == "xiaox.runtime" else None
    independent = (
        quality.get("status") == "PASS"
        and quality.get("metrics", {}).get("verified_business_receipts", 0) > 0
        if quality is not None
        else report.get("accepted") is True
        and report.get("independently_verified_steps", 0) > 0
        and verification_supports_business_completion(report)
    )
    verified = (
        run.status in SUCCEEDED_STATES
        and independent
        and not execution_result_error(run.final_output)
    )
    failed = bool(
        run.status == "failed"
        and len(run.steps) == len(run.tool_calls) == 1
        and _failed_execution_receipt(run, run.steps[0], run.tool_calls[0]) is not None
    )
    decomposition = (
        quality["decomposition_quality"] if quality is not None else grade_decomposition(run)
    )
    evidence = {
        "status": run.status,
        "verification": report,
        "output_sha256": digest(run.final_output),
        "calls": [
            {
                "call_id": call.call_id,
                "status": call.status,
                "error": call.error,
                "output_sha256": digest(call.output),
                "contract_sha256": (call.metadata.get("verification_contract") or {}).get(
                    "contract_sha256"
                ),
                "report_sha256": (call.metadata.get("verification") or {}).get("report_sha256"),
            }
            for call in run.tool_calls
        ],
        "decomposition_quality": decomposition,
    }
    if quality is not None:
        evidence["trace_quality"] = quality
    return {
        "report": report,
        "quality": quality,
        "decomposition": decomposition,
        "verified": verified,
        "failed": failed,
        "evidence_sha256": digest(evidence),
    }


def _record_committed_run(store: LearningStore, db, record: AgentRunRecord) -> dict[str, Any]:
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.agent_orchestrator.task_models import (
        mod_id_of_run,
        task_from_run,
        tenant_id_of_run,
    )
    from app.neuro_bus.routing.features import build_routing_features

    run = _record_to_run(record)
    if run is None or (run.run_id, run.user_id, run.status) != (
        record.run_id,
        record.user_id,
        record.status,
    ):
        raise ValueError("learning source does not match committed run identity")
    if run.status not in AGENT_TERMINAL_STATES:
        return {"ok": False, "reason": "source_not_terminal"}
    task = _source_task_context(run)
    runtime = _object(run.metadata.get("runtime_context"))
    routing = _object(run.metadata.get("routing_decision"))
    task = task_context_of(run)
    identity = task_from_run(run)
    _replanning_decisions(run)
    outcome = _independent_run_outcome(run)
    report, quality, decomposition = (
        outcome[key] for key in ("report", "quality", "decomposition")
    )
    verified, failed = outcome["verified"], outcome["failed"]
    processor = str(routing.get("processor") or "")
    decision_id = str(routing.get("event_id") or "")
    decision = (
        db.scalar(
            select(NeuroEventLog).where(
                NeuroEventLog.event_type == "learning.routing_feedback.v1",
                NeuroEventLog.correlation_id == decision_id,
                NeuroEventLog.side_effect == "learning_routing_decision",
            )
        )
        if decision_id
        else None
    )
    decision_payload = _object(json.loads(decision.payload)) if decision is not None else {}
    original = _object(decision_payload.get("extra"))
    attributable = bool(
        processor in {"reflex", "subconscious", "conscious"}
        and decision_payload.get("decision_bound") is True
        and decision_payload.get("event_id") == decision_id
        and digest(
            {key: value for key, value in decision_payload.items() if key not in {"ts", "event_id"}}
        )
        == decision_id
        and decision_payload.get("outcome") == "routing_decision"
        and decision_payload.get("action") == processor
        and str(original.get("user_id") or "") == run.user_id
        and str(original.get("tenant_id") or "") == tenant_id_of_run(run)
        and str(original.get("mod_id") or "") == mod_id_of_run(run)
        and original.get("run_id") == run.run_id
        and original.get("input_sha256") == digest(run.message)
        and original.get("policy_version") == routing.get("policy_version")
    )
    pattern_kind = _decomposition_kind(decomposition, verified=verified, failed=failed)
    extra = {
        "source": "agent_run_sql_readback",
        "run_id": run.run_id,
        "task_id": identity.task_id,
        "root_run_id": identity.root_run_id,
        "turn_id": str(task.get("turn_id") or runtime.get("turn_id") or ""),
        "user_id": run.user_id,
        "tenant_id": tenant_id_of_run(run),
        "mod_id": mod_id_of_run(run),
        "evidence_sha256": outcome["evidence_sha256"],
        "source_payload_sha256": digest(json.loads(record.payload_json)),
        "verification_status": report["status"],
        "model_versions": [{"model": c.model, "provider": c.provider} for c in run.llm_calls],
        "tool_versions": [
            {"tool_id": c.tool_id, "action": c.action, "version": c.metadata.get("tool_version")}
            for c in run.tool_calls
        ],
        "policy_version": str(original.get("policy_version") or "") if attributable else "",
        "weights_sha256": original.get("weights_sha256") if attributable else None,
        "assignment_id": original.get("assignment_id") if attributable else None,
        "assignment_probability": original.get("assignment_probability") if attributable else None,
        "cohort_value": original.get("cohort_value") if attributable else None,
        "decision_event_id": decision_id if attributable else "",
        "release_epoch": original.get("release_epoch", "") if attributable else "",
        "behavior_probabilities": original.get("behavior_probabilities") if attributable else None,
        "routing_attribution": "verified" if attributable else "missing_routing_decision",
        "independent": bool(verified or failed),
        "decomposition_experience": _decomposition_experience(
            run,
            decomposition,
            kind=pattern_kind,
        ),
    }
    if quality is not None:
        extra.update(
            trace_quality_status=quality.get("status"),
            trace_quality_sha256=quality.get("sha256"),
            original_goal_coverage_status=decomposition.get("dimensions", {})
            .get("goal_coverage", {})
            .get("status"),
        )
    result = store.append(
        {
            "trace_id": run.run_id,
            "features": decision_payload.get("features")
            if attributable
            else build_routing_features(run.message),
            "action": processor,
            "latency_ms": None,
            "outcome": "feedback:task_outcome",
            "reward": 1.0 if verified else 0.0 if failed else None,
            "sla_hit": None,
            "success": True if verified else False if failed else None,
            "extra": extra,
        },
        session=db,
        attested=bool((verified or failed) and attributable),
        decomposition_attested=pattern_kind != "diagnostic",
        blocked_reason="missing_routing_decision"
        if (verified or failed) and not attributable
        else "independent_result_unavailable"
        if not (verified or failed)
        else "",
    )
    replanning = _record_replanning_outcomes(
        store, db, run, extra, verified=verified, failed=failed
    )
    insert_once(
        db,
        TaskLifecycleIdempotency,
        {
            "module": SOURCE_MODULE,
            "tenant_id": record.user_id,
            "idem_key": _source_key(record),
            "fingerprint": record.updated_at,
            "task_id": run.run_id,
        },
    )
    db.execute(
        update(TaskLifecycleIdempotency)
        .where(
            TaskLifecycleIdempotency.module == SOURCE_MODULE,
            TaskLifecycleIdempotency.tenant_id == record.user_id,
            TaskLifecycleIdempotency.idem_key == _source_key(record),
            TaskLifecycleIdempotency.fingerprint < record.updated_at,
        )
        .values(fingerprint=record.updated_at)
    )
    return {
        **result,
        "replanning_experiences": len(replanning),
        "replanning_inserted": sum(row["inserted"] for row in replanning),
        "reason": "sample_recorded"
        if result["eligible"]
        else "missing_routing_decision"
        if not attributable
        else "independent_result_unavailable",
    }


def _decomposition_experience(
    run, report: dict[str, Any], *, kind: str = "diagnostic"
) -> dict[str, Any]:
    """Keep structural facts only; descriptions, parameters and outputs stay in SQL."""
    body = {
        key: report.get(key)
        for key in (
            "protocol",
            "status",
            "rules_sha256",
            "rule_set_sha256",
            "plan_sha256",
            "plan_revision",
            "goal_digest",
            "scope_ref",
            "trace_ref",
            "sha256",
        )
    }
    graph = report.get("plan_history_status") == "PASS"
    body.update(
        kind=kind,
        training_eligible=False,
        interpretation="verified_execution_pattern_not_proof_of_optimal_decomposition"
        if kind != "diagnostic"
        else "diagnostic_observation_not_verified_task_success",
        intent_sha256=digest(run.intent),
        source_scope="validated_plan_graph"
        if graph
        else "sdk_public_plan_observations_not_executable_plan_graphs",
        node_count=len(run.steps) if graph else None,
        dependency_count=sum(len(step.depends_on) for step in run.steps) if graph else None,
        # These are the actual PlanGraph execution nodes, not a model's suggested
        # structure. A new plan still has to validate every tool and permission.
        nodes=[
            {
                "node_ref": digest(step.node_id),
                "tool_id": step.tool_id,
                "action": step.action,
                "depends_on": [digest(value) for value in step.depends_on],
                "status": step.status,
            }
            for step in run.steps
            if graph
        ],
        dimension_status={
            name: {key: value.get(key) for key in ("status", "evidence_level", "points")}
            for name, value in (report.get("dimensions") or {}).items()
            if isinstance(value, dict)
        },
        vetoes=dict(report.get("vetoes") or {}),
        goal_contributions=list(report.get("goal_contributions") or []),
        frozen_obligation_coverage=dict(report.get("frozen_obligation_coverage") or {}),
        listed_goal_verification=dict(report.get("listed_goal_verification") or {}),
        failure_attribution=list(report.get("failure_attribution") or []),
        observed_at=run.updated_at,
        applicability="requires_current_tools_permissions_data_and_budget_validation",
        applicability_verified=False,
    )
    if not graph and report.get("sdk_plan_observations", {}).get("status") == "PASS":
        from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

        history = run.metadata.get("decomposition_sdk_plan_history") or []
        last = history[-1] if history else {}
        body.update(plan_sha256=last.get("plan_digest"), plan_revision=last.get("plan_version"))
        calls = (run.metadata.get("xiaox_runtime") or {}).get("calls") or {}
        body["observed_actions"] = [
            {
                "tool_id": call.get("tool_id"),
                "action": call.get("action"),
                "receipt_ref": digest(call.get("child_run_id")),
            }
            for call in calls.values()
            if isinstance(call, dict) and receipt_verified(call)
        ]
    return {**body, "projection_sha256": digest(body)}


def _validated_source(record: AgentRunRecord):
    """Isolate persisted data-shape failures, leaving grader defects visible."""
    return validate_run_source(
        record, decode=lambda payload: _run_source_adapter().validate_json(payload, strict=True)
    )


def recall_decomposition_experiences(
    *,
    identity: dict[str, Any],
    intent: str,
    available_actions: set[tuple[str, str]],
    rule_set_sha256: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Recall scoped verified patterns as planning context, never as authorization."""
    if not identity.get("user_id") or not rule_set_sha256:
        return []

    def verify_source(record: AgentRunRecord, projection: dict[str, Any]) -> bool:
        from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

        # Rebuild scope and facts from the original run. An internally consistent
        # projection hash is not proof that it belongs to this tenant or source.
        run = _validated_source(record)
        if (
            run is None
            or run.user_id != str(identity["user_id"])
            or (tenant_id_of_run(run), mod_id_of_run(run))
            != (str(identity.get("tenant_id") or ""), str(identity.get("mod_id") or ""))
        ):
            return False
        outcome = _independent_run_outcome(run)
        decomposition = outcome["decomposition"]
        kind = _decomposition_kind(
            decomposition, verified=outcome["verified"], failed=outcome["failed"]
        )
        return kind != "diagnostic" and projection == _decomposition_experience(
            run, decomposition, kind=kind
        )

    return get_learning_store().decomposition_experiences(
        scope_for(identity),
        intent_sha256=digest(intent),
        available_actions=available_actions,
        rule_set_sha256=rule_set_sha256,
        limit=limit,
        verify_source=verify_source,
    )


def verify_replanning_sources(
    *,
    scope: str,
    event_ids: list[str],
    store: LearningStore | None = None,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    from app.application.replanning_experience import verify_replanning_sources as verify

    return verify(scope=scope, event_ids=event_ids, store=store, deadline=deadline)


def recall_replanning_experiences(
    *,
    user_id: str,
    tenant_id: str,
    mod_id: str,
    allowed_actions: set[str] | set[tuple[str, str]] | list[str] | None,
    limit: int = 3,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    from app.application.replanning_experience import recall_replanning_experiences as recall

    return recall(
        user_id=user_id,
        tenant_id=tenant_id,
        mod_id=mod_id,
        allowed_actions=allowed_actions,
        limit=limit,
        deadline=deadline,
    )


def record_verified_run_feedback(*, run_id: str, user_id: str) -> dict[str, Any]:
    """Reload the exact owner's original SQL receipt; assertions are not inputs."""
    store = get_learning_store()
    with store.transaction() as db:
        record = db.scalar(
            select(AgentRunRecord).where(
                AgentRunRecord.run_id == run_id,
                AgentRunRecord.user_id == user_id,
            )
        )
        if record is None:
            return {"ok": False, "reason": "source_not_found"}
        try:
            return _record_committed_run(store, db, record)
        except _SourceTaskIdentityError:
            return {
                "ok": False,
                "inserted": False,
                "eligible": False,
                "reason": "source_task_identity_unavailable",
            }


def reconcile_verified_run_feedback(*, limit: int = 50) -> dict[str, Any]:
    """Recover a crash after task commit, with sample and source ACK in one UoW."""
    store = get_learning_store()
    with store.transaction() as db:
        failure_body = TaskLifecycleRecord.body_json
        if db.get_bind().dialect.name == "sqlite":
            source_version = func.json_extract(failure_body, "$.source_version")
            retry_after = func.json_extract(failure_body, "$.retry_after")
        else:
            source_version = func.json_extract_path_text(cast(failure_body, JSON), "source_version")
            retry_after = func.json_extract_path_text(cast(failure_body, JSON), "retry_after")
        deferred = exists(
            select(TaskLifecycleRecord.task_id).where(
                TaskLifecycleRecord.module == "neuro.learning.source-error.v1",
                TaskLifecycleRecord.tenant_id == AgentRunRecord.user_id,
                TaskLifecycleRecord.task_id == AgentRunRecord.run_id,
                source_version == AgentRunRecord.updated_at,
                cast(retry_after, Float) > time.time(),
            )
        )
        acknowledged = exists(
            select(TaskLifecycleIdempotency.idem_key).where(
                TaskLifecycleIdempotency.module == SOURCE_MODULE,
                TaskLifecycleIdempotency.tenant_id == AgentRunRecord.user_id,
                TaskLifecycleIdempotency.idem_key == AgentRunRecord.run_id,
                TaskLifecycleIdempotency.fingerprint == AgentRunRecord.updated_at,
            )
        )
        records = list(
            db.scalars(
                select(AgentRunRecord)
                .where(
                    AgentRunRecord.status.in_(AGENT_TERMINAL_STATES),
                    ~acknowledged,
                    ~deferred,
                )
                .order_by(AgentRunRecord.updated_at, AgentRunRecord.run_id)
                .limit(max(1, min(limit, 500)))
            )
        )
        results = []
        source_errors = 0
        for row in records:
            try:
                with db.begin_nested():
                    result = _record_committed_run(store, db, row)
                results.append(result)
                failure = db.get(
                    TaskLifecycleRecord, ("neuro.learning.source-error.v1", row.user_id, row.run_id)
                )
                if failure is not None:
                    db.delete(failure)
            except (ValueError, UnicodeDecodeError) as exc:
                # Data errors are quarantined per source; an unavailable DB
                # still aborts the batch. A bad historic receipt cannot starve
                # unrelated tenants or acquire a successful source ACK.
                source_errors += 1
                failure = db.get(
                    TaskLifecycleRecord, ("neuro.learning.source-error.v1", row.user_id, row.run_id)
                )
                previous = json.loads(failure.body_json) if failure else {}
                attempts = int(previous.get("attempts") or 0) + 1
                body = canonical(
                    {
                        "source_version": row.updated_at,
                        "error": type(exc).__name__,
                        "attempts": attempts,
                        "retry_after": time.time() + min(3600, 30 * 2 ** min(attempts, 7)),
                    }
                )
                if failure is not None:
                    failure.body_json = body
                else:
                    insert_once(
                        db,
                        TaskLifecycleRecord,
                        {
                            "module": "neuro.learning.source-error.v1",
                            "tenant_id": row.user_id,
                            "task_id": row.run_id,
                            "body_json": body,
                        },
                    )
        return {
            "observed": len(records),
            "acknowledged": len(results),
            "inserted": sum(bool(r.get("inserted")) for r in results),
            "eligible": sum(bool(r.get("eligible")) for r in results),
            "missing_routing_decision": sum(
                r.get("reason") == "missing_routing_decision" for r in results
            ),
            "source_errors": source_errors,
        }


def migrate_legacy_feedback(path: Path, *, limit: int = 500) -> dict[str, Any]:
    """Import a bounded complete JSONL batch; checkpoint only after SQL commit.

    Historic logs are observations, not independent business evidence. Rotation
    reimports idempotently; an incomplete final line stays behind the cursor.
    """
    if not path.is_file():
        return {"imported": 0, "pending": False}
    store = get_learning_store()
    key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()
    with store.transaction() as db:
        insert_once(
            db,
            TaskLifecycleRecord,
            {
                "module": "neuro.learning.import.v1",
                "tenant_id": "host",
                "task_id": key,
                "body_json": "{}",
            },
        )
        record = db.get(
            TaskLifecycleRecord, ("neuro.learning.import.v1", "host", key), with_for_update=True
        )
        if record is None:
            raise ValueError("legacy feedback checkpoint missing")
        state = json.loads(record.body_json)
        stat = path.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        offset = int(state.get("offset") or 0)
        reset = identity != state.get("file_identity") or stat.st_size < offset
        with path.open("rb") as prefix_stream:
            prefix_size = int(state.get("prefix_size") or 0)
            if prefix_size and hashlib.sha256(
                prefix_stream.read(prefix_size)
            ).hexdigest() != state.get("prefix_sha256"):
                reset = True
        if reset:
            offset = 0
        imported = 0
        with path.open("rb") as stream:
            stream.seek(offset)
            for _ in range(max(1, min(limit, 500))):
                line = stream.readline(1024 * 1024 + 1)
                if len(line) > 1024 * 1024:
                    raise ValueError("legacy feedback row exceeds 1 MiB")
                if not line or not line.endswith(b"\n"):
                    break
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("legacy feedback row is not an object")
                    if not isinstance(row.get("extra", {}), dict):
                        raise ValueError("legacy feedback metadata is not an object")
                    canonical(row).encode("utf-8")
                except (ValueError, UnicodeDecodeError, UnicodeEncodeError):
                    row = {
                        "outcome": "legacy.invalid",
                        "trace_id": hashlib.sha256(line).hexdigest(),
                        "features": [],
                        "extra": {"source": "legacy_jsonl", "parse_error": True},
                    }
                imported += int(store.append(row, session=db).get("inserted", False))
                offset = stream.tell()
            stream.seek(0)
            prefix_size = min(offset, 4096)
            prefix_sha256 = hashlib.sha256(stream.read(prefix_size)).hexdigest()
        # The insert/write lock and row lock serialize importers. Samples and
        # this offset are committed together; failures roll back both.
        record.body_json = canonical(
            {
                "offset": offset,
                "file_identity": identity,
                "resynchronized": reset,
                "updated_at": time.time(),
                "prefix_size": prefix_size,
                "prefix_sha256": prefix_sha256,
            }
        )
        return {
            "imported": imported,
            "offset": offset,
            "pending": offset < stat.st_size,
            "resynchronized": reset,
        }


def run_learning_tick(
    *,
    window_size: int = 10000,
    update_threshold: int = 1000,
    epsilon: float = 0.1,
    lr: float = 0.001,
    log_path: Path | None = None,
) -> dict[str, Any]:
    from app.application.replanning_evolution import run_replanning_candidate_tick
    from app.neuro_bus.routing.learning_consumer import consume_learning_feedback
    from app.neuro_bus.routing.policy_paths import resolve_policy_file

    recovery = reconcile_verified_run_feedback()
    try:
        legacy = migrate_legacy_feedback(log_path or resolve_policy_file("routing_decisions.jsonl"))
    except (ValueError, OSError, UnicodeDecodeError, UnicodeEncodeError) as exc:
        legacy = {"status": "blocked", "error": type(exc).__name__}
    result = consume_learning_feedback(
        window_size=window_size, update_threshold=update_threshold, epsilon=epsilon, lr=lr
    )
    optimization = run_replanning_candidate_tick(
        store=get_learning_store(), max_seconds=5, max_candidates=1
    )
    statistics = get_learning_store().statistics()
    if legacy.get("status") == "blocked":
        result.update(status="degraded", reason="legacy_import_blocked")
    if statistics["blocked_source_errors"]:
        result.update(status="degraded", reason="invalid_source_receipt")
    if statistics["verified_samples"] == 0 and statistics["blocked_missing_routing_decision"]:
        result.update(status="blocked", reason="missing_routing_decision")
    elif (
        statistics["verified_samples"] == 0 and statistics["blocked_independent_result_unavailable"]
    ):
        result.update(status="blocked", reason="independent_result_unavailable")
    return {
        **result,
        **statistics,
        "source_recovery": recovery,
        "legacy_import": legacy,
        "replanning_optimization": optimization,
    }


def maybe_trigger_online_learner() -> dict[str, Any]:
    """窗口够大时触发策略增量更新（不碰意图分类器）。"""
    try:
        return run_learning_tick()
    except RECOVERABLE_ERRORS as exc:
        logging.getLogger(__name__).debug("maybe_trigger_online_learner failed", exc_info=True)
        return {
            "updated": False,
            "version": None,
            "reason": "error",
            "status": "error",
            "error": type(exc).__name__,
            "backlog": None,
        }
