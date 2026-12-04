"""One bounded learning tick on the existing recovery worker and SQL ledger."""

from __future__ import annotations

import copy
import math
import time
from collections.abc import Callable
from typing import Any

from app.infrastructure.neuro_learning import (
    digest,
    get_learning_store,
    logged_propensity,
    valid_features,
)
from app.neuro_bus.routing.online_learner import OnlineLearner
from app.neuro_bus.routing.policy_nn import (
    evaluate_replanning_candidate,
    get_policy,
    learning_sample_sha256,
    load_learned_policy,
    replanning_lineage_current,
    replanning_local_label,
    replanning_source_rows,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

PROCESSORS = {"reflex": 0, "subconscious": 1, "conscious": 2}
MIN_EVALUATION = 20
MAX_SAMPLE_AGE_SECONDS = 90 * 86400


def _eligible_sample(row: dict[str, Any]) -> bool:
    if not isinstance(row, dict) or not isinstance(row.get("extra"), dict):
        return False
    reward, recorded = row.get("reward"), row.get("ts")
    extra = row["extra"]
    return bool(
        row.get("eligible") is True
        and row.get("purpose") != "replanning"
        and row.get("source_validation", {}).get("status") != "INVALID"
        and type(row.get("success")) is bool
        and row.get("action") in PROCESSORS
        and valid_features(row.get("features"))
        and logged_propensity(row) is not None
        and (
            "trace_quality_status" not in extra
            or extra.get("original_goal_coverage_status") == "PASS"
        )
        and not isinstance(reward, bool)
        and isinstance(reward, (int, float))
        and math.isfinite(reward)
        and 0 <= reward <= 1
        and (row["success"] is True or reward == 0)
        and not isinstance(recorded, bool)
        and isinstance(recorded, (int, float))
        and math.isfinite(recorded)
        and time.time() - MAX_SAMPLE_AGE_SECONDS <= recorded <= time.time() + 60
    )


def _task_identity(row: dict[str, Any]) -> str:
    extra = row["extra"]
    return str(extra.get("root_run_id") or extra["task_id"])


def _holdout(row: dict[str, Any]) -> bool:
    # All revisions and retries of a business task stay in the same partition.
    return int(digest(_task_identity(row))[:8], 16) % 5 == 0


def _supported_propensities(row: dict[str, Any]) -> list[float] | None:
    probabilities = row["extra"].get("behavior_probabilities")
    if (
        logged_propensity(row) is None
        or not isinstance(probabilities, list)
        or any(value < 0.05 for value in probabilities)
    ):
        return None
    return [float(value) for value in probabilities]


def _metric(policy: Any, rows: list[dict[str, Any]]) -> list[float] | None:
    from app.neuro_bus.routing.policy_nn import torch

    if (
        policy is None
        or torch is None
        or not rows
        or any(_supported_propensities(row) is None for row in rows)
    ):
        return None
    device = next(policy.parameters()).device
    features = torch.tensor([r["features"] for r in rows], dtype=torch.float32, device=device)
    with torch.no_grad():
        logits = policy(features)
        if logits.shape != (len(rows), len(PROCESSORS)) or not torch.isfinite(logits).all():
            return None
        selected = logits.argmax(dim=1).tolist()
    # Inverse propensity evaluation uses ONLY the reward of the actually taken
    # action. A failed action never proves that another action would succeed.
    return [
        float(row["reward"]) / row["extra"]["behavior_probabilities"][PROCESSORS[row["action"]]]
        if choice == PROCESSORS[row["action"]]
        else 0.0
        for choice, row in zip(selected, rows, strict=True)
    ]


def _ips_diagnostics(policy: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
    from app.neuro_bus.routing.policy_nn import torch

    if torch is None or not callable(policy) or not rows:
        return {"available": False}
    features = torch.tensor(
        [row["features"] for row in rows],
        dtype=torch.float32,
        device=next(policy.parameters()).device,
    )
    with torch.no_grad():
        logits = policy(features)
        if logits.shape != (len(rows), len(PROCESSORS)) or not torch.isfinite(logits).all():
            return {"available": False, "reason": "invalid_policy_predictions"}
        choices = logits.argmax(dim=1).tolist()
    weights = [
        1.0 / propensity
        if choice == PROCESSORS[row["action"]] and (propensity := logged_propensity(row))
        else 0.0
        for choice, row in zip(choices, rows, strict=True)
    ]
    total, squares = sum(weights), sum(weight * weight for weight in weights)
    return {
        "available": True,
        "matched": sum(weight > 0 for weight in weights),
        "effective_sample_size": total * total / squares if squares else 0.0,
        "max_weight": max(weights, default=0.0),
        "weight_sum": total,
    }


def _source_manifest(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "event_id": row["event_id"],
            "purpose": row.get("purpose", "routing"),
            "sample_sha256": learning_sample_sha256(row),
            **{
                key: row.get("extra", {}).get(key)
                for key in (
                    "run_id",
                    "root_run_id",
                    "task_id",
                    "user_id",
                    "tenant_id",
                    "mod_id",
                    "source_payload_sha256",
                    "decision_event_id",
                    "policy_version",
                    "evidence_sha256",
                    "model_versions",
                    "tool_versions",
                    "trace_quality_sha256",
                    "original_goal_coverage_status",
                )
            },
        }
        for row in rows
    ]


def _evaluate(
    scope: str, candidate: dict[str, Any], rows: list[dict[str, Any]], baseline: Any = None
) -> dict[str, Any]:
    model = load_learned_policy(scope, candidate)
    frozen = candidate.get("experiment", {}).get("baseline_artifact")
    baseline = (
        baseline
        if baseline is not None
        else (load_learned_policy(scope, frozen) if isinstance(frozen, dict) else None)
    )
    candidate_rewards, baseline_rewards = _metric(model, rows), _metric(baseline, rows)
    supported = candidate_rewards is not None and baseline_rewards is not None
    diagnostics = (
        {
            "candidate": _ips_diagnostics(model, rows),
            "baseline": _ips_diagnostics(baseline, rows),
        }
        if supported
        else {}
    )
    insufficient = any(
        item.get("available") and item.get("effective_sample_size", 0) < MIN_EVALUATION
        for item in diagnostics.values()
    )
    missing_diagnostics = not diagnostics or any(
        item.get("available") is not True for item in diagnostics.values()
    )
    supported = supported and not insufficient and not missing_diagnostics
    improvement_lower_bound = None
    if candidate_rewards is not None and baseline_rewards is not None:
        differences = [a - b for a, b in zip(candidate_rewards, baseline_rewards, strict=True)]
        max_weight = max(1.0 / min(row["extra"]["behavior_probabilities"]) for row in rows)
        # A conservative bounded-reward confidence bound. Point estimates or
        # imitation accuracy alone can never publish a policy.
        improvement_lower_bound = sum(differences) / len(rows) - max_weight * math.sqrt(
            2 * math.log(40) / len(rows)
        )
    return {
        "count": len(rows),
        "candidate": sum(candidate_rewards) / len(rows) if candidate_rewards is not None else None,
        "baseline": sum(baseline_rewards) / len(rows) if baseline_rewards is not None else None,
        "supported": supported,
        "support_reason": "insufficient_effective_sample_size"
        if insufficient
        else "supported"
        if supported
        else "missing_logged_action_support_or_predictions",
        "importance_weights": diagnostics,
        "method": "ips_observed_business_reward" if supported else "missing_logged_action_support",
        "improvement_lower_bound": improvement_lower_bound,
        "evidence_sha256": digest([r["event_id"] for r in rows]),
        "task_ids": sorted({_task_identity(row) for row in rows}),
        "baseline_sha256": frozen.get("sha256") if isinstance(frozen, dict) else None,
        "source_manifest": _source_manifest(rows),
    }


def _improved(evaluation: dict[str, Any]) -> bool:
    return bool(
        evaluation.get("count", 0) >= MIN_EVALUATION
        and evaluation.get("candidate") is not None
        and evaluation.get("baseline") is not None
        and evaluation.get("supported") is True
        and evaluation.get("improvement_lower_bound") is not None
        and evaluation["improvement_lower_bound"] > 0.01
    )


def _advance_candidate(scope: str, state: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    _advance_active_policy(scope, state, rows)
    candidate = state.get("candidate")
    if not candidate:
        return
    if candidate["stage"] == "shadow":
        excluded = set(candidate["training_task_ids"]) | set(candidate["holdout"]["task_ids"])
        shadow = {str(_task_identity(row)): row for row in state.get("shadow_window", [])}
        shadow.update(
            {
                _task_identity(row): row
                for row in rows
                if _task_identity(row) not in excluded
                and row["sequence"] > candidate["created_sequence"]
            }
        )
        state["shadow_window"] = list(shadow.values())[-500:]
        if len(shadow) < MIN_EVALUATION:
            return
        evaluation = _evaluate(scope, candidate, list(shadow.values()))
        candidate["shadow"] = evaluation
        candidate["evaluation_source_manifest"] = [
            *candidate.get("holdout", {}).get("source_manifest", []),
            *evaluation.get("source_manifest", []),
        ]
        if (
            evaluation.get("supported") is not True
            or candidate["holdout"].get("supported") is not True
        ):
            candidate.update(
                acceptance="BLOCKED", acceptance_reason="independent_comparison_unavailable"
            )
            return
        if _improved(evaluation) and _improved(candidate["holdout"]):
            # The current Retort approvals bind prompt/source releases, not this
            # scoped NN artifact. Keep evaluation durable without fabricating a grant.
            candidate.update(
                acceptance="BLOCKED", acceptance_reason="policy_release_authorization_unavailable"
            )
        else:
            candidate["stage"] = "rejected"
            state["last_rejection"] = {
                "version": candidate["version"],
                "reason": "independent_shadow_did_not_improve",
            }
        return


def _advance_active_policy(scope: str, state: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    candidate = state.get("active_policy")
    if not candidate or state.get("mode") not in {"canary", "full"}:
        return
    monitoring = {str(_task_identity(row)): row for row in state.get("monitor_window", [])}
    monitoring.update(
        {
            _task_identity(row): row
            for row in rows
            if row["extra"].get("policy_version") == candidate["version"]
            and row.get("scope") == scope
            and row.get("eligible") is True
            and row.get("sequence", 0) > state.get("monitor_after_sequence", 0)
            and row["extra"].get("release_epoch") == state.get("release_epoch")
        }
    )
    state["monitor_window"] = list(monitoring.values())[-500:]
    if len(monitoring) < MIN_EVALUATION:
        return
    success_rate = sum(row["success"] is True for row in monitoring.values()) / len(monitoring)
    baseline_rate = candidate["baseline_success_rate"]
    candidate["production_evaluation"] = {
        "count": len(monitoring),
        "success_rate": success_rate,
        "evidence_sha256": digest([r["event_id"] for r in monitoring.values()]),
    }
    if success_rate < baseline_rate - 0.05:
        previous = state.get("previous_policy")
        if previous and previous.get("version") == candidate["version"]:
            previous = None
        state.update(
            active_policy=previous,
            previous_policy=None,
            mode="full" if previous else "shadow",
            canary_ratio=1.0 if previous else 0.0,
            last_rollback={
                "version": candidate["version"],
                "reason": "business_outcome_regression",
            },
        )
        candidate["stage"] = "rolled_back"
        if state.get("candidate"):
            state["candidate"]["stage"] = (
                "rolled_back"
                if state["candidate"]["version"] == candidate["version"]
                else "rejected"
            )
        state.update(monitor_window=[], monitor_after_sequence=state["offset"])
        state["release_epoch"] = digest(["rollback", state["offset"], state.get("release_epoch")])
    elif state["mode"] == "canary":
        candidate.update(
            acceptance="BLOCKED", acceptance_reason="policy_release_authorization_unavailable"
        )


def _refresh_state_sources(
    store,
    scope: str,
    state: dict[str, Any],
    *,
    revalidate_source: Callable[[dict[str, Any]], bool],
) -> None:
    """Invalidate stale labels and derived policies before consuming another sample."""
    window_names = (
        "window",
        "holdout",
        "shadow_window",
        "monitor_window",
        "replanning_window",
        "outcome_window",
    )
    references = [row for name in window_names for row in state.get(name, [])]
    artifacts = [
        state.get(key)
        for key in ("candidate", "active_policy", "previous_policy", "replanning_evolution")
    ]
    for artifact in artifacts:
        if isinstance(artifact, dict):
            references.extend(artifact.get("source_manifest", []))
            references.extend(artifact.get("evaluation_source_manifest", []))
    current = {row["event_id"]: row for row in store.refresh_samples(scope, references)}
    for row in current.values():
        if _eligible_sample(row):
            revalidate_source(row)
    removed = 0
    for name in window_names:
        keep = []
        for previous in state.get(name, []):
            row = current.get(previous.get("event_id"))
            accepted = row is not None and (
                name == "outcome_window"
                or (
                    row.get("source_validation", {}).get("status") != "INVALID"
                    and (
                        row.get("purpose") == "replanning"
                        if name == "replanning_window"
                        else _eligible_sample(row)
                    )
                )
            )
            if accepted:
                keep.append(row)
            else:
                removed += 1
        state[name] = keep
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        lineage = [
            *artifact.get("source_manifest", []),
            *artifact.get("evaluation_source_manifest", []),
        ]
        invalid = [
            ref.get("event_id")
            for ref in lineage
            if ref.get("event_id") not in current
            or current[ref["event_id"]].get("source_validation", {}).get("status") == "INVALID"
        ]
        if invalid:
            artifact.update(
                stage="invalidated",
                acceptance="BLOCKED",
                lineage_status="INVALID",
                acceptance_reason="source_evidence_revoked_or_changed",
                invalid_source_ids=invalid,
            )
    active = state.get("active_policy")
    if isinstance(active, dict) and active.get("lineage_status") == "INVALID":
        previous = state.get("previous_policy")
        if previous and previous.get("lineage_status") == "INVALID":
            previous = None
        state.update(
            active_policy=previous,
            previous_policy=None,
            mode="full" if previous else "shadow",
            canary_ratio=1.0 if previous else 0.0,
            monitor_window=[],
            release_epoch=digest(
                ["source_invalidated", state.get("offset"), state.get("release_epoch")]
            ),
            last_rollback={
                "version": active.get("version"),
                "reason": "source_evidence_revoked_or_changed",
            },
        )
    state["invalidated_samples"] = removed


def _outcome_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = {
        "window_tasks": len(rows),
        "verified_success": 0,
        "verified_failure": 0,
        "unknown": 0,
        "withdrawn_evidence": 0,
    }
    for row in rows:
        validation = row.get("source_validation", {})
        if validation.get("status") == "INVALID":
            counts["unknown"] += 1
            counts["withdrawn_evidence"] += validation.get("reason") == "source_revoked"
        else:
            key = (
                "verified_success"
                if row.get("success") is True
                else "verified_failure"
                if row.get("success") is False
                else "unknown"
            )
            counts[key] += 1
    return counts


def _prepare_replanning(store, scope: str, state: dict[str, Any], window_size: int) -> None:
    native = state.setdefault("replanning_learning", {})
    observations = state.get("replanning_window", [])
    candidate = native.get("candidate")
    references = list(observations)
    if isinstance(candidate, dict):
        candidate["acceptance"] = "BLOCKED"
        references += candidate.get("source_manifest", [])
        references += candidate.get("evaluation_source_manifest", [])
    current = replanning_source_rows(store, scope, references)
    state["replanning_window"] = [
        current[row["event_id"]]
        for row in observations
        if row["event_id"] in current
        and learning_sample_sha256(row) == learning_sample_sha256(current[row["event_id"]])
    ]
    state["invalidated_samples"] = state.get("invalidated_samples", 0) + (
        len(observations) - len(state["replanning_window"])
    )
    if isinstance(candidate, dict) and (
        candidate.get("purpose") != "replanning"
        or not replanning_lineage_current(
            candidate.get("source_manifest", []) + candidate.get("evaluation_source_manifest", []),
            current,
        )
    ):
        candidate.update(
            stage="invalidated",
            acceptance="BLOCKED",
            lineage_status="INVALID",
            acceptance_reason="source_evidence_revoked_or_changed",
        )
    labels = [row for row in state["replanning_window"] if replanning_local_label(row) is not None]
    retained = {row["event_id"] for row in state["replanning_window"]}
    if isinstance(candidate, dict):
        retained.update(candidate.get("training_sample_ids", []))
    acknowledged = set(native.get("trained_sample_ids", [])) & retained
    heldout = {_task_identity(row): row for row in labels if _holdout(row)}
    native.update(
        purpose="replanning",
        observed_decisions=len(state["replanning_window"]),
        trainable_local_labels=len(labels),
        window=[row for row in labels if not _holdout(row) and row["event_id"] not in acknowledged],
        holdout=list(heldout.values())[-max(MIN_EVALUATION, window_size // 5) :],
        trained_sample_ids=sorted(acknowledged),
    )


def _consume_replanning(
    store,
    scope: str,
    token: str,
    state: dict[str, Any],
    *,
    window_size: int,
    update_threshold: int,
    epsilon: float,
    lr: float,
) -> dict[str, Any]:
    native = state["replanning_learning"]

    def result(reason: str, *, updated: bool = False) -> dict[str, Any]:
        native.update(
            reason=reason,
            status="CANDIDATE"
            if updated
            else "BLOCKED"
            if native["observed_decisions"]
            else "EMPTY",
        )
        return {
            key: native[key]
            for key in ("status", "reason", "observed_decisions", "trainable_local_labels")
        } | {
            "updated": updated,
            "version": (native.get("candidate") or {}).get("version"),
            "training_count": len(native["window"]),
            "holdout_roots": len(native["holdout"]),
        }

    pending = native.get("pending_batch")
    if not native["observed_decisions"] and not pending:
        return result("no_original_replanning_decisions")
    if not native["trainable_local_labels"] and not pending:
        return result("independent_local_action_attribution_unavailable")
    baseline = get_policy(
        scope=scope,
        purpose="replanning",
        policy_version=pending["baseline_policy"]["policy_version"] if pending else None,
    )
    if baseline is None:
        if pending:
            native["last_aborted_batch"] = {
                "batch_id": pending["batch_id"],
                "reason": "baseline_policy_unavailable",
            }
            native["pending_batch"] = None
        return result("baseline_policy_unavailable")
    identity = dict(baseline.policy_identity)
    candidate = native.get("candidate")
    if (
        candidate
        and candidate.get("stage") in {"shadow", "canary"}
        and identity
        != {"policy_version": candidate["version"], "weights_sha256": candidate["sha256"]}
    ):
        candidate.update(
            acceptance="BLOCKED", acceptance_reason="policy_release_authorization_unavailable"
        )
        return result("policy_release_authorization_unavailable")
    if pending is None:
        if len(native["window"]) < update_threshold:
            return result("below_threshold")
        if len(native["holdout"]) < MIN_EVALUATION:
            return result("independent_holdout_pending")
        body = {
            "purpose": "replanning",
            "baseline_policy": identity,
            "configuration": {
                "window_size": window_size,
                "update_threshold": update_threshold,
                "epsilon": epsilon,
                "lr": lr,
            },
            "source_manifest": _source_manifest(native["window"]),
            "evaluation_source_manifest": _source_manifest(native["holdout"]),
        }
        pending = {**body, "batch_id": digest([scope, body])}
        native["pending_batch"] = pending
        # Freeze the baseline, exact roots and configuration in the existing
        # lease before compute. Restart retries this batch, not a newer policy.
        store.checkpoint(scope, token, state)
    references = pending["source_manifest"] + pending["evaluation_source_manifest"]
    current = replanning_source_rows(store, scope, references)
    if (
        pending.get("purpose") != "replanning"
        or pending.get("batch_id")
        != digest([scope, {key: value for key, value in pending.items() if key != "batch_id"}])
        or identity != pending["baseline_policy"]
        or not replanning_lineage_current(references, current)
    ):
        native["last_aborted_batch"] = {
            "batch_id": pending["batch_id"],
            "reason": "prepared_batch_source_or_baseline_changed",
        }
        native["pending_batch"] = None
        return result("prepared_batch_source_or_baseline_changed")
    training = [current[ref["event_id"]] for ref in pending["source_manifest"]]
    heldout = [current[ref["event_id"]] for ref in pending["evaluation_source_manifest"]]
    if (
        len({_task_identity(row) for row in heldout}) < MIN_EVALUATION
        or {_task_identity(row) for row in training} & {_task_identity(row) for row in heldout}
        or any(_holdout(row) for row in training)
        or any(not _holdout(row) for row in heldout)
    ):
        return result("independent_root_partition_invalid")
    learner = OnlineLearner(purpose="replanning", **pending["configuration"])
    actions = learner.action_space
    for row in training:
        learner.record_decision(
            row["features"],
            actions.index(row["action"]),
            success=row["success"],
            reward=None,
            propensity=None,
            local_outcome=replanning_local_label(row),
        )
    version = learner.update_policy(scope=scope, version=pending["batch_id"], base_policy=baseline)
    candidate = learner.last_candidate
    if not version or not candidate:
        native["last_error"] = learner.last_error or "candidate_update_failed"
        return result(native["last_error"])
    candidate.update(
        training_task_ids=sorted({_task_identity(row) for row in training}),
        training_sample_ids=[row["event_id"] for row in training],
        source_manifest=pending["source_manifest"],
        evaluation_source_manifest=pending["evaluation_source_manifest"],
        lineage_status="VALID",
        created_sequence=state["offset"],
        batch_id=pending["batch_id"],
        acceptance="BLOCKED",
        acceptance_reason="policy_release_authorization_unavailable",
    )
    candidate["holdout"] = evaluate_replanning_candidate(scope, candidate, heldout)
    current = replanning_source_rows(store, scope, references)
    approved = get_policy(
        scope=scope, purpose="replanning", policy_version=identity["policy_version"]
    )
    if (
        not replanning_lineage_current(references, current)
        or approved is None
        or approved.policy_identity != identity
    ):
        candidate.update(
            stage="invalidated",
            lineage_status="INVALID",
            acceptance_reason="source_or_baseline_changed_during_training",
        )
        native["candidate"] = candidate
        native["pending_batch"] = None
        return result("source_or_baseline_changed_during_training")
    native.update(
        candidate=candidate,
        pending_batch=None,
        training_ack={"batch_id": pending["batch_id"], "version": version},
        trained_sample_ids=sorted(
            set(native["trained_sample_ids"]) | set(candidate["training_sample_ids"])
        ),
        window=[],
        last_success=time.time(),
        last_error="",
    )
    return result("shadow_candidate_created", updated=True)


def _consume_scope(
    scope: str, *, window_size: int, update_threshold: int, epsilon: float, lr: float
) -> dict[str, Any]:
    store = get_learning_store()
    claimed = store.claim(scope)
    if claimed is None:
        return {"scope": scope, "updated": False, "reason": "consumer_busy"}
    token, state = claimed
    result: dict[str, Any] = {"scope": scope, "updated": False, "version": None}
    try:
        from app.application.neuro_learning import revalidate_learning_sample

        source_checks: dict[str, bool] = {}

        def source_current(row: dict[str, Any]) -> bool:
            extra = row["extra"]
            if (
                extra.get("source") != "agent_run_sql_readback"
                and "trace_quality_status" not in extra
            ):
                return True
            try:
                key = digest(
                    {
                        name: value
                        for name, value in row.items()
                        if name not in {"sequence", "source_validation"}
                    }
                )
            except (ValueError, TypeError):
                return False
            if key not in source_checks:
                source_checks[key] = revalidate_learning_sample(row, store=store)
            if not source_checks[key]:
                row["source_validation"] = {
                    "status": "INVALID",
                    "reason": "source_verification_failed",
                }
            return source_checks[key]

        def eligible_now(row: dict[str, Any]) -> bool:
            return _eligible_sample(row) and source_current(row)

        _refresh_state_sources(store, scope, state, revalidate_source=source_current)
        offset = int(state.get("offset") or 0)
        rows = store.samples(scope, offset)
        window = {_task_identity(row): row for row in state.get("window", []) if eligible_now(row)}
        holdout = {
            _task_identity(row): row for row in state.get("holdout", []) if eligible_now(row)
        }
        for key in ("shadow_window", "monitor_window"):
            state[key] = [row for row in state.get(key, []) if eligible_now(row)]
        replanning = {
            row["extra"]["decision_event_id"]: row for row in state.get("replanning_window", [])
        }
        outcomes = {_task_identity(row): row for row in state.get("outcome_window", [])}
        for row in rows:
            if row.get("source_validation", {}).get("status") == "INVALID":
                if row.get("outcome") == "feedback:task_outcome" and row.get("extra", {}).get(
                    "task_id"
                ):
                    key = _task_identity(row)
                    outcomes[key] = row
                    window.pop(key, None)
                    holdout.pop(key, None)
                continue
            if (
                row.get("purpose") == "replanning"
                and row.get("outcome") == "feedback:replanning_outcome"
            ):
                replanning[row["extra"]["decision_event_id"]] = row
                continue
            if row.get("outcome") != "feedback:task_outcome" or not row.get("extra", {}).get(
                "task_id"
            ):
                continue
            key = _task_identity(row)
            # Late unknown/revoked feedback replaces the old positive label as
            # surely as a verified outcome replaces a previously unknown one.
            window.pop(key, None)
            holdout.pop(key, None)
            for name in ("shadow_window", "monitor_window"):
                state[name] = [old for old in state.get(name, []) if _task_identity(old) != key]
            outcomes[key] = row
            if eligible_now(row):
                (holdout if _holdout(row) else window)[key] = row
        outcome_window = list(outcomes.values())[-window_size:]
        state.update(
            offset=rows[-1]["sequence"] if rows else offset,
            window=list(window.values())[-window_size:],
            holdout=list(holdout.values())[-max(MIN_EVALUATION, window_size // 5) :],
            replanning_window=list(replanning.values())[-window_size:],
            outcome_window=outcome_window,
            outcome_counts=_outcome_counts(outcome_window),
            last_observed=time.time(),
            last_error="",
            blocked_samples=sum(
                row.get("eligible") is True and not eligible_now(row) for row in rows
            ),
        )
        _prepare_replanning(store, scope, state, window_size)
        # Window and consumed sequence advance atomically BEFORE compute. If
        # compute crashes or a dependency is absent, the next process reloads it.
        store.checkpoint(scope, token, state)
        # Evaluation has its own durable ACK within this same control record.
        # A crash after ingestion cannot discard shadow/canary business results.
        evaluation_rows = store.samples(scope, int(state.get("evaluation_offset") or 0))
        evaluation_eligible = [row for row in evaluation_rows if eligible_now(row)]
        evaluated_state = copy.deepcopy(state)
        _advance_candidate(scope, evaluated_state, evaluation_eligible)
        if evaluation_rows:
            evaluated_state["evaluation_offset"] = evaluation_rows[-1]["sequence"]
        state = evaluated_state
        pending = state.get("candidate", {}).get("stage") in {"shadow", "canary"}
        if pending:
            result["reason"] = (
                "policy_release_authorization_unavailable"
                if state["candidate"].get("acceptance_reason")
                == "policy_release_authorization_unavailable"
                else "awaiting_independent_evaluation"
            )
        elif len(state["window"]) < update_threshold:
            result["reason"] = "below_threshold"
        elif len(state["holdout"]) < MIN_EVALUATION:
            result["reason"] = "independent_holdout_pending"
        else:
            learner = OnlineLearner(
                window_size=window_size, update_threshold=update_threshold, epsilon=epsilon, lr=lr
            )
            for row in state["window"]:
                action = PROCESSORS[row["action"]]
                learner.record_decision(
                    row["features"],
                    action,
                    reward=row["reward"],
                    success=row["success"],
                    sla_hit=row.get("sla_hit"),
                    propensity=logged_propensity(row),
                )
            version = digest(
                [
                    scope,
                    {
                        key: (state.get("active_policy") or {}).get(key)
                        for key in ("version", "sha256")
                    },
                    [r["event_id"] for r in state["window"]],
                ]
            )
            new_version = learner.update_policy(scope=scope, version=version)
            candidate = learner.last_candidate
            if new_version and candidate:
                evaluation = _evaluate(scope, candidate, state["holdout"])
                candidate.update(
                    status="candidate",
                    acceptance="BLOCKED",
                    acceptance_reason="independent_holdout_and_authorization_required",
                    holdout=evaluation,
                    created_sequence=state["offset"],
                    training_task_ids=[_task_identity(r) for r in state["window"]],
                    training_sample_ids=[r["event_id"] for r in state["window"]],
                    source_manifest=_source_manifest(state["window"]),
                    evaluation_source_manifest=_source_manifest(state["holdout"]),
                    lineage_status="VALID"
                    if all(
                        row.get("source_validation", {}).get("status") == "VALID"
                        for row in [*state["window"], *state["holdout"]]
                    )
                    else "UNKNOWN",
                    baseline_success_rate=sum(r["success"] is True for r in state["holdout"])
                    / len(state["holdout"]),
                )
                # Even a successful offline comparison starts in shadow. No
                # training row is used for holdout or fresh shadow evaluation.
                state.update(
                    candidate=candidate, window=[], shadow_window=[], last_success=time.time()
                )
                result.update(updated=True, version=new_version, reason="shadow_candidate_created")
            else:
                result["reason"] = learner.last_error or "candidate_update_failed"
                state["last_error"] = result["reason"]
        result["replanning_training"] = _consume_replanning(
            store,
            scope,
            token,
            state,
            window_size=window_size,
            update_threshold=update_threshold,
            epsilon=epsilon,
            lr=lr,
        )
        if result["replanning_training"].get("updated") and not result["updated"]:
            result.update(
                updated=True,
                version=result["replanning_training"]["version"],
                purpose="replanning",
                reason="replanning_shadow_candidate_created",
            )
        store.checkpoint(scope, token, state, release=True)
        result.update(
            window_size=len(state["window"]),
            offset=state["offset"],
            backlog=store.backlog(scope, state["offset"]),
            mode=state.get("mode", "shadow"),
            canary_ratio=state.get("canary_ratio", 0.0),
            last_success=state.get("last_success"),
            last_error=state.get("last_error", ""),
            invalidated_samples=state.get("invalidated_samples", 0),
            outcome_counts=state.get("outcome_counts", {}),
            replanning_window_size=len(state.get("replanning_window", [])),
        )
        return result
    except RECOVERABLE_ERRORS as exc:
        state["last_error"] = type(exc).__name__
        try:
            store.checkpoint(scope, token, state, release=True)
        except RECOVERABLE_ERRORS:
            pass  # A lost lease remains recoverable by its current owner.
        return {**result, "reason": "consumer_error", "error": type(exc).__name__}


def consume_learning_feedback(
    *,
    window_size: int = 10000,
    update_threshold: int = 1000,
    epsilon: float = 0.1,
    lr: float = 0.001,
) -> dict[str, Any]:
    if window_size < update_threshold or update_threshold < 1:
        raise ValueError("durable learning window must cover the update threshold")
    results = [
        _consume_scope(
            scope,
            window_size=window_size,
            update_threshold=update_threshold,
            epsilon=epsilon,
            lr=lr,
        )
        for scope in get_learning_store().scopes()
    ]
    return {
        "updated": any(row.get("updated") for row in results),
        "version": next((row["version"] for row in results if row.get("updated")), None),
        "reason": "no_verified_samples" if not results else "consumed",
        "backlog": sum(row.get("backlog", 0) for row in results),
        "window_size": sum(row.get("window_size", 0) for row in results),
        "replanning_training": {
            "status": "CANDIDATE"
            if any(row.get("replanning_training", {}).get("updated") for row in results)
            else "BLOCKED"
            if any(row.get("replanning_window_size") for row in results)
            else "EMPTY",
            "reason": next(
                (
                    row["replanning_training"]["reason"]
                    for row in results
                    if row.get("replanning_training", {}).get("updated")
                    or row.get("replanning_training", {}).get("trainable_local_labels")
                ),
                "independent_local_action_attribution_unavailable"
                if any(row.get("replanning_window_size") for row in results)
                else "no_original_replanning_decisions",
            ),
            "observed_decisions": sum(row.get("replanning_window_size", 0) for row in results),
            "trainable_local_labels": sum(
                row.get("replanning_training", {}).get("trainable_local_labels", 0)
                for row in results
            ),
        },
        "scopes": results,
    }
