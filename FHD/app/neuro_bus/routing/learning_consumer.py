"""One bounded learning tick on the existing recovery worker and SQL ledger."""

from __future__ import annotations

import copy
import math
import time
from typing import Any

from app.infrastructure.neuro_learning import (
    digest,
    get_learning_store,
    logged_propensity,
    valid_features,
)
from app.neuro_bus.routing.online_learner import OnlineLearner
from app.neuro_bus.routing.policy_nn import load_learned_policy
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
    if logged_propensity(row) is None or any(value < 0.05 for value in probabilities):
        return None
    return probabilities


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
        selected = policy(features).argmax(dim=1).tolist()
    # Inverse propensity evaluation uses ONLY the reward of the actually taken
    # action. A failed action never proves that another action would succeed.
    return [
        float(row["reward"]) / row["extra"]["behavior_probabilities"][PROCESSORS[row["action"]]]
        if choice == PROCESSORS[row["action"]]
        else 0.0
        for choice, row in zip(selected, rows, strict=True)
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
        "method": "ips_observed_business_reward" if supported else "missing_logged_action_support",
        "improvement_lower_bound": improvement_lower_bound,
        "evidence_sha256": digest([r["event_id"] for r in rows]),
        "task_ids": sorted({_task_identity(row) for row in rows}),
        "baseline_sha256": frozen.get("sha256") if isinstance(frozen, dict) else None,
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

        def eligible_now(row: dict[str, Any]) -> bool:
            if not _eligible_sample(row):
                return False
            extra = row["extra"]
            if (
                extra.get("source") != "agent_run_sql_readback"
                and "trace_quality_status" not in extra
            ):
                return True
            try:
                key = digest(row)
            except (ValueError, TypeError):
                return False
            if key not in source_checks:
                source_checks[key] = revalidate_learning_sample(row, store=store)
            return source_checks[key]

        offset = int(state.get("offset") or 0)
        rows = store.samples(scope, offset)
        eligible = [row for row in rows if eligible_now(row)]
        window = {_task_identity(row): row for row in state.get("window", []) if eligible_now(row)}
        holdout = {
            _task_identity(row): row for row in state.get("holdout", []) if eligible_now(row)
        }
        for key in ("shadow_window", "monitor_window"):
            state[key] = [row for row in state.get(key, []) if eligible_now(row)]
        for row in eligible:
            (holdout if _holdout(row) else window)[_task_identity(row)] = row
        state.update(
            offset=rows[-1]["sequence"] if rows else offset,
            window=list(window.values())[-window_size:],
            holdout=list(holdout.values())[-max(MIN_EVALUATION, window_size // 5) :],
            last_observed=time.time(),
            last_error="",
            blocked_samples=sum(
                row.get("eligible") is True and not eligible_now(row) for row in rows
            ),
        )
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
                    source_manifest=[
                        {
                            "event_id": row["event_id"],
                            **{
                                key: row["extra"].get(key)
                                for key in (
                                    "policy_version",
                                    "evidence_sha256",
                                    "model_versions",
                                    "tool_versions",
                                    "trace_quality_sha256",
                                    "original_goal_coverage_status",
                                )
                            },
                        }
                        for row in state["window"]
                    ],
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
        store.checkpoint(scope, token, state, release=True)
        result.update(
            window_size=len(state["window"]),
            offset=state["offset"],
            backlog=store.backlog(scope, state["offset"]),
            mode=state.get("mode", "shadow"),
            canary_ratio=state.get("canary_ratio", 0.0),
            last_success=state.get("last_success"),
            last_error=state.get("last_error", ""),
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
        "scopes": results,
    }
