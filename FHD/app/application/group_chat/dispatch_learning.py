"""SQL-derived dispatch calibration and Retort gates in the existing policy manifest.

No traffic or task is created here. Only the original dispatched employee can
supply an outcome; all live choices still pass the dispatcher's hard filters.
"""

from __future__ import annotations

import copy
import hmac
import logging
import math
from collections import Counter
from typing import Any

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.run_knowledge import (
    _dispatch_outcome,
    _valid_dispatch_decision,
    employee_execution_metrics,
)
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.neuro_bus.routing.policy_paths import read_policy_manifest, update_policy_manifest
from app.utils.operational_errors import RECOVERABLE_ERRORS

DEFAULT_WEIGHTS = {"match": 0.55, "verified_quality": 0.25, "capacity": 0.15, "efficiency": 0.05}
PROTOCOL = "xcagi.dispatch-policy.v1"
NAMESPACE = "employee_dispatch"
logger = logging.getLogger(__name__)


def _observe_policy_change(scope, result):
    """NeuroBus/OTel observation only; the event can never authorize a policy."""
    from app.utils.operational_errors import BOUNDARY_ERRORS

    try:
        from app.neuro_bus.bus import get_neuro_bus
        from app.neuro_bus.events.events_base import EventMetadata, NeuroEvent
        from app.neuro_bus.tracer import get_trace_context

        bus = get_neuro_bus()
        if bus.is_running:
            trace = get_trace_context()
            bus.publish(
                NeuroEvent(
                    "dispatch.policy.changed",
                    {**scope, **result},
                    metadata=EventMetadata(
                        source="dispatch_learning",
                        domain="evolution",
                        correlation_id=canonical_hash(scope),
                        trace_id=trace.get("trace_id"),
                    ),
                )
            )
    except BOUNDARY_ERRORS:
        logger.exception("Dispatch policy observation failed after manifest publication")


def seal_dispatch_selection(decision: dict[str, Any]) -> dict[str, Any]:
    """Seal the host's final rankings before attaching them to dispatch contracts."""
    from app.infrastructure.auth.agent_mod_scope import _actor_proof

    value = copy.deepcopy({k: v for k, v in decision.items() if k != "host_selection_seal"})
    seal = {"protocol": "xcagi.dispatch-selection.v1", "selection_sha256": canonical_hash(value)}
    seal["proof"] = _actor_proof(seal)
    value["host_selection_seal"] = seal
    return value


def _valid_selection(decision):
    if not isinstance(decision, dict):
        return False
    sealed = seal_dispatch_selection(decision)
    return sealed["host_selection_seal"] == decision.get("host_selection_seal")


def _seal_state(state):
    from app.infrastructure.auth.agent_mod_scope import _actor_proof

    value = copy.deepcopy({key: item for key, item in state.items() if key != "integrity_proof"})
    value["integrity_proof"] = _actor_proof(
        {"protocol": "xcagi.dispatch-policy-state.v1", "state": value}
    )
    return value


def _check_state(state):
    # A persisted approval covers its exact candidate, cohort and phase. Editing
    # a stage label or copying another candidate's live actor grant cannot publish.
    if state and state.get("integrity_proof") != _seal_state(state)["integrity_proof"]:
        raise ValueError("dispatch policy state seal mismatch")


def _scope(context):
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    _bound_actor(context)
    return {
        "user_id": str(context["user_id"]),
        "tenant_id": str(context.get("tenant_id") or ""),
        "mod_id": str((context.get("_mod_authorization") or {}).get("mod_id") or ""),
    }


def _publisher(context):
    from app.application.tenant_rbac_policy import owner_permission_for_user
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    actor = _bound_actor(context)
    if actor.role != "admin" and not owner_permission_for_user(actor):
        raise ValueError("dispatch policy publication requires a current owner or administrator")


def _signed_receipt(value):
    from app.infrastructure.auth.agent_mod_scope import _actor_proof

    result = {"protocol": PROTOCOL, **value}
    result["proof"] = _actor_proof(result)
    result["receipt_sha256"] = canonical_hash(result)
    return result


def _valid_receipt(receipt, scope):
    from app.infrastructure.auth.agent_mod_scope import _actor_proof

    if not isinstance(receipt, dict) or receipt.get("protocol") != PROTOCOL:
        return False
    value = {k: v for k, v in receipt.items() if k not in {"proof", "receipt_sha256"}}
    return (
        receipt.get("scope_sha256") == canonical_hash(scope)
        and hmac.compare_digest(str(receipt.get("proof") or ""), _actor_proof(value))
        and receipt.get("receipt_sha256")
        == canonical_hash({k: v for k, v in receipt.items() if k != "receipt_sha256"})
    )


def _observation(run, scope, repository=None):
    decision = _valid_dispatch_decision(run)
    if (
        decision is None
        or run.metadata.get("dispatch_history")
        or any(decision[key] != value for key, value in scope.items())
    ):
        return None
    selection = decision["selection"]
    if not _valid_selection(selection):
        return None
    task_id = (run.metadata.get("dispatch_contract") or {}).get("requirements", {}).get("task_id")
    if selection.get("tasks") and (
        not isinstance(selection.get("assignments"), dict)
        or set(selection["assignments"]) != set(selection["tasks"])
        or selection["assignments"].get(task_id) != decision["employee_id"]
    ):
        return None
    ranking = (selection.get("tasks") or {}).get(task_id, selection)
    selected = [
        row
        for row in ranking.get("candidates", [])
        if isinstance(row, dict) and row.get("employee_id") == decision["employee_id"]
    ]
    if len(selected) != 1 or selected[0].get("excluded_reasons"):
        return None
    features = selected[0].get("components") or {}
    if set(features) != set(DEFAULT_WEIGHTS) or any(
        type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1
        for v in features.values()
    ):
        return None
    receipt = selection.get("policy_receipt") or {}
    if receipt and not _valid_receipt(receipt, scope):
        return None
    runtime = run.metadata.get("runtime_context") or {}
    original_turn = str(runtime.get("group_message_id") or runtime.get("turn_id") or "")
    if receipt and (
        not original_turn
        or receipt.get("source_id") != original_turn
        or receipt.get("decision_key") != canonical_hash([scope, original_turn])
    ):
        return None
    task = run.metadata.get("task_context") or {}
    source_group = receipt.get("decision_key") or str(
        task.get("root_run_id") or task.get("turn_id") or decision["task_id"]
    )
    tool_calls = list({call.call_id: call for call in run.tool_calls}.values())
    llm_calls = list({call.call_id: call for call in run.llm_calls}.values())
    metrics = employee_execution_metrics(run, repository)
    row = {
        "id": run.run_id,
        "created_at": run.created_at,
        "source_group": canonical_hash([scope, source_group]),
        "task_id": task_id or decision["task_id"],
        "expected_tasks": sorted(selection.get("tasks") or [decision["task_id"]]),
        "employee_id": decision["employee_id"],
        "capability_versions": decision["capability_versions"],
        "features": features,
        "success": _dispatch_outcome(run),
        "policy_receipt": receipt,
        "decision_sha256": decision["decision_sha256"],
        **metrics,
    }
    row["evidence_sha256"] = canonical_hash(
        {
            "observation": row,
            "calls": [call.to_dict() for call in tool_calls + llm_calls],
            "status": run.status,
            "output": run.final_output,
        }
    )
    return row


def _observations(repository, scope, candidate_ids, limit):
    rows, before, scanned, seen = [], None, 0, set()
    while scanned < limit:
        page = repository.list_dispatch_history(
            **scope, employee_ids=candidate_ids, limit=min(100, limit - scanned), before=before
        )
        if not page:
            break
        scanned += len(page)
        for run in page:
            row = _observation(run, scope, repository)
            if row is not None and row["id"] not in seen:
                rows.append(row)
                seen.add(row["id"])
        cursor = (page[-1].updated_at, page[-1].run_id)
        if before is not None and cursor >= before:
            break
        before = cursor
    return rows, scanned


def _artifact_valid(artifact):
    return isinstance(artifact, dict) and artifact.get("candidate_sha256") == canonical_hash(
        {k: v for k, v in artifact.items() if k != "candidate_sha256"}
    )


def _recheck_sources(repository, artifact, scope):
    result = []
    for source in artifact["sources"]:
        run = repository.get(source["id"])
        observed = _observation(run, scope, repository) if run is not None else None
        if observed is None or observed["evidence_sha256"] != source["evidence_sha256"]:
            raise ValueError("sealed dispatch learning evidence changed")
        result.append(observed)
    return result


def _propose(rows, baseline, scope):
    from retort_dispatch_contracts import dispatch_holdout_verdict

    from app.neuro_bus.routing.online_learner import OnlineLearner

    versions = {}
    for row in rows:
        versions.setdefault(row["employee_id"], row["capability_versions"])
    identities = Counter((row["source_group"], row["task_id"]) for row in rows)
    verified = [
        row
        for row in rows
        if type(row["success"]) is bool
        and identities[row["source_group"], row["task_id"]] == 1
        and row["capability_versions"] == versions[row["employee_id"]]
    ]
    groups = sorted(
        {row["source_group"] for row in verified}, key=lambda group: canonical_hash([scope, group])
    )
    indices = {group: index % 5 for index, group in enumerate(groups)}
    train, validation, holdout = (
        [row for row in verified if indices[row["source_group"]] in partition][:100]
        for partition in ({0, 1, 2}, {3}, {4})
    )
    if len(train) < 18 or len(validation) < 6 or len(holdout) < 6:
        return None
    fit = OnlineLearner.fit_dispatch_weights(train, validation, baseline=baseline)
    if fit["improved"] is not True:
        return None
    verdict = dispatch_holdout_verdict(
        train, validation, holdout, baseline=baseline, candidate=fit["weights"]
    )
    if verdict["status"] != "candidate_for_approval":
        return None
    artifact = {
        "scope": scope,
        "weights": fit["weights"],
        "baseline": baseline,
        "capability_versions": versions,
        "sources": [
            {"id": row["id"], "evidence_sha256": row["evidence_sha256"]}
            for row in train + validation + holdout
        ],
        "partitions": [
            [row["source_group"] for row in part] for part in (train, validation, holdout)
        ],
        "offline_evidence": verdict,
    }
    artifact["candidate_sha256"] = canonical_hash(artifact)
    return artifact


def _aggregate(rows):
    grouped = {}
    for row in rows:
        grouped.setdefault(row["source_group"], {})[row["id"]] = row
    result = []
    for group, values in grouped.items():
        members = list(values.values())
        tasks = [row["task_id"] for row in members]
        complete = len(tasks) == len(set(tasks)) and all(
            set(row["expected_tasks"]) == set(tasks) for row in members
        )
        item = {
            "source_group": group,
            "created_at": min(row["created_at"] for row in members),
            "success": all(row["success"] for row in members)
            if complete and all(type(row["success"]) is bool for row in members)
            else None,
            "sources": [
                {"id": row["id"], "evidence_sha256": row["evidence_sha256"]} for row in members
            ],
        }
        for key in ("cost_units", "duration_ms"):
            item[key] = (
                sum(row[key] for row in members)
                if complete and all(row[key] is not None for row in members)
                else None
            )
        item["evidence_sha256"] = canonical_hash(item)
        result.append(item)
    return sorted(result, key=lambda row: (row["created_at"], row["source_group"]))


def _cohort(repository, rows, pending, scope, variant, *, phase="canary", size=20):
    """Keep the first 20 assigned groups even when they later leave the scan window."""
    frozen = pending.setdefault("cohort_sources", {}).setdefault(phase + ":" + variant, {})
    matched = {
        row["id"]: row
        for row in rows
        if (
            row["policy_receipt"].get("candidate_sha256") == pending["artifact"]["candidate_sha256"]
            and row["policy_receipt"].get("phase") == phase
            and row["policy_receipt"].get("variant") == variant
        )
    }
    for sources in frozen.values():
        for run_id in sources:
            run = repository.get(run_id)
            row = _observation(run, scope, repository) if run else None
            if row is None:
                raise ValueError("an assigned dispatch experiment observation is unavailable")
            matched[run_id] = row
    for row in sorted(matched.values(), key=lambda item: (item["created_at"], item["id"])):
        group = row["source_group"]
        if group not in frozen and len(frozen) < size:
            frozen[group] = []
        if group in frozen and row["id"] not in frozen[group] and len(frozen[group]) < 64:
            frozen[group].append(row["id"])
    selected = [copy.deepcopy(row) for row in matched.values() if row["source_group"] in frozen]
    for row in selected:
        if row["capability_versions"] != pending["artifact"]["capability_versions"].get(
            row["employee_id"]
        ):
            row["success"] = None
    return _aggregate(selected)


def _maintain(repository, scope, rows, state):
    from retort_dispatch_contracts import dispatch_experiment_verdict, dispatch_holdout_verdict

    active, pending = state.get("active"), state.get("pending")
    for current in (active, pending):
        if current is None:
            continue
        artifact = current["artifact"]
        if not _artifact_valid(artifact) or artifact["scope"] != scope:
            raise ValueError("dispatch candidate seal mismatch")
        _recheck_sources(repository, artifact, scope)
        if (current is active or current.get("stage") == "canary") and not current.get("grant"):
            raise ValueError("dispatch policy requires its original candidate approval")
        if current.get("grant"):
            try:
                _publisher(current["grant"])
            except RECOVERABLE_ERRORS:
                state.update(active=None, pending=None, status="authorization_revoked")
                return state
    if active:
        reference = []
        for source in active["reference"]:
            run = repository.get(source["id"])
            row = _observation(run, scope, repository) if run is not None else None
            if row is None or row["evidence_sha256"] != source["evidence_sha256"]:
                raise ValueError("promoted dispatch evidence changed")
            reference.append(row)
        observed = _aggregate(
            [
                row
                for row in rows
                if (
                    row["policy_receipt"].get("applied_candidate_sha256")
                    == active["artifact"]["candidate_sha256"]
                    and (
                        row["policy_receipt"].get("phase") != "canary"
                        or row["policy_receipt"].get("variant") == "control"
                    )
                )
            ]
        )
        verdict = dispatch_experiment_verdict(
            _aggregate(reference), list(reversed(observed)), rollback=True
        )
        if verdict["status"] == "rollback":
            state.update(active=None, pending=None, status="rolled_back", rollback=verdict)
            return state
    if pending and pending["stage"] == "canary":
        artifact = pending["artifact"]
        control = _cohort(repository, rows, pending, scope, "control")
        treatment = _cohort(repository, rows, pending, scope, "candidate")
        verdict = dispatch_experiment_verdict(control, treatment)
        pending["evaluation"] = verdict
        if verdict["status"] == "promote":
            state["active"] = {
                "artifact": artifact,
                "grant": pending["grant"],
                "reference": [source for row in treatment[:20] for source in row["sources"]],
            }
            state.update(pending=None, status="promoted")
        elif verdict["status"] == "no_verified_improvement":
            pending["stage"] = "rejected"
            state["status"] = "candidate_rejected"
    elif pending and pending["stage"] == "shadow":
        groups = _cohort(repository, rows, pending, scope, "control", phase="shadow", size=10)
        if len(groups) == 10 and all(type(row["success"]) is bool for row in groups):
            artifact = pending["artifact"]
            sources = _recheck_sources(repository, artifact, scope)
            shadow = [
                _observation(repository.get(source["id"]), scope, repository)
                for row in groups
                for source in row["sources"]
            ]
            verdict = dispatch_holdout_verdict(
                [row for row in sources if row["source_group"] in artifact["partitions"][0]],
                [row for row in sources if row["source_group"] in artifact["partitions"][1]],
                shadow[:100],
                baseline=artifact["baseline"],
                candidate=artifact["weights"],
            )
            pending["shadow_evidence"] = verdict
            pending["shadow_sources"] = [source for row in groups for source in row["sources"]]
        else:
            pending["shadow_evidence"] = {
                "status": "insufficient_evidence",
                "observed_groups": len(groups),
            }
    if state.get("pending") is None or state["pending"]["stage"] == "rejected":
        previous_evidence = set(state.get("fit_source_evidence", []))
        available = {row["evidence_sha256"] for row in rows if type(row["success"]) is bool}
        if len(available - previous_evidence) >= 30:
            baseline = (
                state["active"]["artifact"]["weights"] if state.get("active") else DEFAULT_WEIGHTS
            )
            artifact = _propose(rows, baseline, scope)
            state["fit_source_evidence"] = sorted(available)
            if artifact:
                state.update(
                    pending={"artifact": artifact, "stage": "shadow"},
                    status="candidate_for_approval",
                )
            elif not artifact:
                state["status"] = "no_verified_improvement"
    return state


def select_dispatch_policy(
    repository: AgentRunRepository,
    *,
    context: dict[str, Any],
    candidate_ids: set[str],
    decision_key: str,
    limit: int = 300,
) -> tuple[dict[str, float] | None, dict[str, Any]]:
    """Bounded maintenance, then return weights and a host-sealed original choice."""
    scope = None
    try:
        if not decision_key or not candidate_ids:
            raise ValueError("stable task identity and authorized candidates required")
        scope = _scope(context)
        key = canonical_hash(scope)
        rows, scanned = _observations(
            repository, scope, candidate_ids, max(1, min(300, int(limit)))
        )
        saved = read_policy_manifest().get(NAMESPACE, {}).get(key)
        _check_state(saved)
        before = saved if saved is not None else {"scope": scope}
        after = _maintain(repository, scope, rows, copy.deepcopy(before))

        def commit(manifest):
            scopes = manifest.setdefault(NAMESPACE, {})
            if scopes.get(key, {"scope": scope}) != before:
                raise ValueError("dispatch policy changed during evaluation")
            scopes[key] = _seal_state(after)

        if after != before:
            update_policy_manifest(commit)
            _observe_policy_change(
                scope, {"status": after.get("status", "observing"), "scanned": scanned}
            )
        active, pending = after.get("active"), after.get("pending")
        current = pending if pending and pending["stage"] in {"shadow", "canary"} else active
        weights = copy.deepcopy(active["artifact"]["weights"] if active else DEFAULT_WEIGHTS)
        phase, variant = "active" if active else "baseline", "candidate" if active else "control"
        decision_digest = canonical_hash([scope, decision_key])
        if current is pending and pending:
            phase, variant = pending["stage"], "control"
            if (
                phase == "canary"
                and int(
                    canonical_hash([pending["artifact"]["candidate_sha256"], decision_digest])[:8],
                    16,
                )
                % 10
                == 0
            ):
                variant, weights = "candidate", copy.deepcopy(pending["artifact"]["weights"])
        receipt = _signed_receipt(
            {
                "scope_sha256": key,
                "source_id": decision_key,
                "decision_key": decision_digest,
                "candidate_sha256": current["artifact"]["candidate_sha256"] if current else "",
                "phase": phase,
                "variant": variant,
                "weights": weights,
                "applied_candidate_sha256": (
                    pending["artifact"]["candidate_sha256"]
                    if pending and phase == "canary" and variant == "candidate"
                    else active["artifact"]["candidate_sha256"]
                    if active
                    else ""
                ),
                "shadow_weights": pending["artifact"]["weights"]
                if pending and pending["stage"] == "shadow"
                else None,
                "status": after.get("status", "insufficient_evidence"),
                "scanned": scanned,
            }
        )
        return weights, receipt
    except RECOVERABLE_ERRORS as exc:
        failure = {"protocol": PROTOCOL, "status": "blocked", "reason": type(exc).__name__}
        if scope is not None:
            failure = _signed_receipt(
                {
                    **failure,
                    "scope_sha256": canonical_hash(scope),
                    "source_id": decision_key,
                    "decision_key": canonical_hash([scope, decision_key]),
                    "candidate_sha256": "",
                    "applied_candidate_sha256": "",
                    "phase": "baseline",
                    "variant": "control",
                    "weights": DEFAULT_WEIGHTS,
                }
            )
        return None, failure


def authorize_dispatch_candidate(
    repository: AgentRunRepository,
    *,
    context: dict[str, Any],
    candidate_sha256: str,
    enabled: bool = True,
) -> dict[str, Any]:
    """Called by an authenticated settings action, never by model proposal fields."""
    scope = _scope(context)
    _publisher(context)
    if type(enabled) is not bool:
        raise ValueError("dispatch experiment authorization must be explicit")
    key = canonical_hash(scope)
    state = read_policy_manifest().get(NAMESPACE, {}).get(key)
    _check_state(state)
    active = (state or {}).get("active")
    if not enabled and active and active["artifact"]["candidate_sha256"] == candidate_sha256:

        def disable(manifest: dict[str, Any]) -> dict[str, Any]:
            current = manifest[NAMESPACE][key]
            if current != state:
                raise ValueError("dispatch policy changed before revocation")
            current.update(active=None, pending=None, status="policy_disabled")
            manifest[NAMESPACE][key] = _seal_state(current)
            return {"candidate_sha256": candidate_sha256, "status": "policy_disabled"}

        result = update_policy_manifest(disable)
        _observe_policy_change(scope, result)
        return result
    pending = (state or {}).get("pending")
    if (
        not pending
        or not _artifact_valid(pending["artifact"])
        or pending["artifact"]["candidate_sha256"] != candidate_sha256
    ):
        raise ValueError("the exact sealed dispatch candidate is required")
    if pending["stage"] not in {"shadow", "canary"}:
        raise ValueError("dispatch candidate is not eligible for a live experiment")
    if enabled and pending.get("shadow_evidence", {}).get("status") != "candidate_for_approval":
        raise ValueError("independent prospective shadow observations are required")
    _recheck_sources(repository, pending["artifact"], scope)
    if enabled:
        _recheck_sources(repository, {"sources": pending["shadow_sources"]}, scope)
    grant = {
        k: copy.deepcopy(context[k])
        for k in (
            "user_id",
            "actor_id",
            "tenant_id",
            "mod_id",
            "active_mod_id",
            "_actor_authorization",
            "_mod_authorization",
        )
        if k in context
    }

    def authorize(manifest: dict[str, Any]) -> dict[str, Any]:
        current = manifest[NAMESPACE][key]
        if current != state:
            raise ValueError("dispatch candidate changed before authorization")
        current["pending"].update(
            stage="canary" if enabled else "shadow", grant=grant if enabled else None
        )
        current["status"] = "canary_authorized" if enabled else "canary_disabled"
        manifest[NAMESPACE][key] = _seal_state(current)
        return {"candidate_sha256": candidate_sha256, "status": current["status"]}

    result = update_policy_manifest(authorize)
    _observe_policy_change(scope, result)
    return result


def dispatch_policy_status(*, context: dict[str, Any]) -> dict[str, Any]:
    """Management projection excludes session proofs and original private records."""
    scope = _scope(context)
    _publisher(context)
    state = read_policy_manifest().get(NAMESPACE, {}).get(canonical_hash(scope), {})
    try:
        _check_state(state)
    except ValueError:
        return {
            "status": "blocked",
            "reason": "dispatch_policy_state_seal_mismatch",
            "scope": scope,
        }
    public = {"status": state.get("status", "insufficient_evidence"), "scope": scope}
    for name in ("active", "pending"):
        current = state.get(name)
        if current:
            artifact = current["artifact"]
            public[name] = {
                "candidate_sha256": artifact["candidate_sha256"],
                "weights": artifact["weights"],
                "baseline": artifact["baseline"],
                "sample_counts": [len(set(part)) for part in artifact["partitions"]],
                "offline_evidence": artifact["offline_evidence"],
                "stage": current.get("stage", "active"),
                "shadow_evidence": current.get("shadow_evidence"),
                "evaluation": current.get("evaluation"),
            }
    return public
