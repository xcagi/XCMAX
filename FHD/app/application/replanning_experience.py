"""Revocable replanning projections of original SQL decisions and outcomes.

This adapter shares the existing NeuroBus ledger and recovery consumer. It never
executes a task or assigns a terminal task reward to an individual revision.
"""

from __future__ import annotations

import json
import time
from typing import Any

from app.db.models.agent import AgentRunRecord
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.infrastructure.neuro_learning import LearningStore, digest, scope_for


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        from app.infrastructure.experience_readback import ReadbackUnavailable

        raise ReadbackUnavailable("recall_timeout")


def _receipt_facts(receipt: dict[str, Any]) -> dict[str, Any]:
    value = {key: item for key, item in receipt.items() if key != "child_updated_at"}
    if isinstance(value.get("state_dimensions"), dict):
        value["state_dimensions"] = {
            key: item for key, item in value["state_dimensions"].items() if key != "delivery_status"
        }
    return value


def _replanning_decisions(run) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Validate original host revision receipts, never reconstruct choices after outcomes."""
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.neuro_learning import _source_task_context
    from app.domain.task_lifecycle.replanning import (
        DECISIONS_KEY,
        FEATURE_SCHEMA,
        PROTOCOL,
        REWARD_CONTRACT,
        STRATEGIES,
        _features,
    )

    decisions = run.metadata.get(DECISIONS_KEY, [])
    if not isinstance(decisions, list) or len(decisions) > 64:
        raise ValueError("invalid original replanning decision window")
    task = _source_task_context(run) if decisions else {}
    events = {event.event_id: (index, event) for index, event in enumerate(run.events, 1)}
    found, seen = [], set()
    for decision in decisions:
        if not isinstance(decision, dict):
            raise ValueError("invalid original replanning decision")
        if any(not isinstance(decision.get(key), str) for key in ("event_id", "decision_id")):
            raise ValueError("invalid original replanning decision identity")
        event_ref = events.get(decision.get("event_id"))
        state = decision.get("before_state")
        if not isinstance(state, dict) or not isinstance(state.get("counts"), dict):
            raise ValueError("missing original replanning before-state")
        if (
            decision.get("protocol") != PROTOCOL
            or decision.get("purpose") != "replanning"
            or decision.get("feature_schema") != FEATURE_SCHEMA
            or decision.get("action_space") != list(STRATEGIES)
            or decision.get("selected_strategy") not in STRATEGIES
            or decision.get("behavior_probability") is not None
            or decision.get("reward_contract") != REWARD_CONTRACT
            or decision.get("reward_rules_sha256") != digest(REWARD_CONTRACT)
            or decision.get("decision_sha256")
            != digest({key: value for key, value in decision.items() if key != "decision_sha256"})
            or (
                decision.get("run_id"),
                decision.get("user_id"),
                decision.get("tenant_id"),
                decision.get("mod_id"),
            )
            != (run.run_id, run.user_id, tenant_id_of_run(run), mod_id_of_run(run))
            or decision.get("goal_contract_digest")
            != (run.metadata.get("runtime_goal_contract") or {}).get("digest")
            or decision.get("root_run_id") != task["root_run_id"]
            or decision.get("task_id") != task["task_id"]
            or decision.get("before_plan_digest") != state.get("plan_digest")
            or decision.get("before_state_sha256") != digest(state)
            or type(decision.get("before_version")) is not int
            or decision["before_version"] != state.get("plan_version")
            or decision.get("after_version") != decision["before_version"] + 1
            or event_ref is None
        ):
            raise ValueError("original replanning decision binding changed")
        try:
            features = _features(state)
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            raise ValueError("invalid frozen replanning feature state") from exc
        position, event = event_ref
        proposal = event.data.get("proposal")
        if (
            not isinstance(proposal, dict)
            or event.event_type != "runtime.hierarchy.revised"
            or position != decision.get("event_sequence")
            or event.created_at != decision.get("created_at")
            or event.data.get("decision_id") != decision.get("decision_id")
            or event.data.get("decision_sha256") != decision.get("decision_sha256")
            or event.data.get("previous_digest") != decision["before_plan_digest"]
            or event.data.get("plan_digest") != decision.get("after_plan_digest")
            or event.data.get("version") != decision["after_version"]
            or proposal.get("strategy") != decision["selected_strategy"]
            or proposal.get("parent_node_id") != decision.get("parent_node_id")
            or decision.get("features") != features
            or decision.get("decision_id") in seen
        ):
            raise ValueError("replanning decision lacks its original host revision event")
        seen.add(decision["decision_id"])
        found.append((decision, proposal))
    return found


def _local_outcome(
    run, decision: dict[str, Any], *, store: LearningStore, deadline: float | None = None
) -> dict[str, Any]:
    # Preserve existing uncredited projections; a later deployment cannot add a
    # contract to a decision that was already executed without one.
    if "local_contract" not in decision:
        return {"status": "unavailable", "success": None, "evidence_sha256": None}
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime.goal_admission import require_goal_inventory
    from app.application.agent_runtime.goal_verification_task import verify_artifact_bytes
    from app.domain.task_lifecycle.agent_runtime_contract import AgentRuntimeContractError
    from app.domain.task_lifecycle.replanning_outcomes import validated_local_outcome
    from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingError, XiaoxBindingStore
    from app.infrastructure.xiaox.receipts import read_call_receipt

    outcome = validated_local_outcome(run, decision)
    if outcome.get("status") == "verified":
        _check_deadline(deadline)
        unavailable = ""
        try:
            require_goal_inventory(run)
        except AgentRuntimeContractError:
            unavailable = "original_goal_inventory_unavailable"
        if not unavailable:
            observed = run.metadata["replanning_local_outcomes"][decision["decision_id"]]
            calls = run.metadata["xiaox_runtime"]["calls"]
            rows = [{"call_id": key, **calls[key]} for key in observed["receipt_manifest"]]
            original = XiaoxBindingStore(
                SQLAlchemyAgentRunRepository(session_factory=store._factory, auto_create=False)
            )
            try:
                for row in rows:
                    _check_deadline(deadline)
                    current = read_call_receipt(original, XiaoxBinding(run), row)
                    _check_deadline(deadline)
                    # A delivery ACK and its row timestamp do not alter the
                    # original business execution or independent verification.
                    if _receipt_facts(current) != _receipt_facts(row["receipt"]):
                        raise XiaoxBindingError("local_receipt_changed", "原局部核验业务回执已变化")
                _check_deadline(deadline)
                verify_artifact_bytes(rows)
                _check_deadline(deadline)
            except XiaoxBindingError as exc:
                unavailable = (
                    "original_local_artifact_unavailable"
                    if exc.code == "goal_artifact_changed"
                    else "original_local_receipt_unavailable"
                )
        if unavailable:
            return {
                **outcome,
                "status": "unknown",
                "independent": False,
                "success": None,
                "evidence_sha256": None,
                "reason": unavailable,
            }
    return outcome


def _replanning_experience(
    run,
    decision: dict[str, Any],
    proposal: dict[str, Any],
    *,
    verified: bool,
    failed: bool,
    evidence_sha256: str,
    store: LearningStore,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Root results are context; no repeated terminal reward is assigned to revisions."""
    from app.domain.task_lifecycle.replanning import replanning_summary

    accounting = replanning_summary(run)
    local_outcome = _local_outcome(run, decision, store=store, deadline=deadline)
    trainable = (
        local_outcome.get("status") == "verified"
        and local_outcome.get("independent") is True
        and type(local_outcome.get("success")) is bool
    )
    kept = {
        key: value for key, value in decision.items() if key not in {"model_identity", "estimates"}
    }
    # Large immutable call snapshots remain in their original SQL decision.
    # The projection keeps the pre-state digest and structural observations.
    kept["before_state"] = {
        key: value for key, value in decision["before_state"].items() if key != "calls"
    }
    kept["before_state_source"] = "original_sql_decision"
    body = {
        "protocol": "xcmax.replanning-experience.v1",
        "decision": kept,
        "required_actions": sorted(
            {
                f"{node['capability']['tool_id']}.{node['capability']['action']}"
                for node in proposal.get("nodes", [])
                if isinstance(node, dict) and isinstance(node.get("capability"), dict)
            }
        ),
        "root_outcome": {
            "status": "verified_success"
            if verified
            else "verified_failure"
            if failed
            else "unknown",
            "success": True if verified else False if failed else None,
            "evidence_sha256": evidence_sha256,
        },
        "local_outcome": local_outcome,
        "credit_assignment": "independently_verified_local_outcome"
        if trainable
        else "independent_local_attribution_unavailable",
        "training_eligible": trainable,
        "behavior_probability": None,
        "reward": None,
        "accounting": {
            "root_total_cost_units": accounting["root_total_cost_units"],
            "root_active_seconds": accounting["root_active_seconds"],
            "revision_interval": accounting["decisions"].get(decision["decision_id"]),
        },
        "observed_at": run.updated_at,
        "interpretation": "observed_local_outcome_not_causal_strategy_advantage"
        if trainable
        else "observed_strategy_and_root_result_not_causal_revision_credit",
        "permission_granted": False,
        "applicability_verified": False,
    }
    return {**body, "projection_sha256": digest(body)}


def _record_replanning_outcomes(
    store: LearningStore, db, run, extra: dict[str, Any], *, verified: bool, failed: bool
) -> list[dict[str, Any]]:
    results = []
    for decision, proposal in _replanning_decisions(run):
        projection = _replanning_experience(
            run,
            decision,
            proposal,
            verified=verified,
            failed=failed,
            evidence_sha256=extra["evidence_sha256"],
            store=store,
        )
        results.append(
            store.append(
                {
                    "purpose": "replanning",
                    "trace_id": run.run_id,
                    "features": decision["features"],
                    "action": decision["selected_strategy"],
                    "outcome": "feedback:replanning_outcome",
                    "reward": None,
                    "success": projection["local_outcome"]["success"]
                    if projection["training_eligible"]
                    else None,
                    "extra": {
                        **{
                            key: value
                            for key, value in extra.items()
                            if key
                            not in {
                                "decomposition_experience",
                                "behavior_probabilities",
                                "routing_attribution",
                            }
                        },
                        "decision_event_id": decision["decision_id"],
                        "host_event_id": decision["event_id"],
                        "input_sha256": decision["goal_contract_digest"],
                        "before_state_sha256": digest(decision["before_state"]),
                        "feature_schema": decision["feature_schema"],
                        "replanning_experience": projection,
                    },
                },
                session=db,
                replanning_attested=True,
            )
        )
    return results


def verify_replanning_sources(
    *,
    scope: str,
    event_ids: list[str],
    store: LearningStore | None = None,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """Resolve review/training references to current scoped host evidence, not caller labels."""
    from pydantic import ValidationError

    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.neuro_learning import (
        _independent_run_outcome,
        _run_source_adapter,
        get_learning_store,
    )

    _check_deadline(deadline)
    store = store or get_learning_store()
    rows = store.refresh_samples(scope, [{"event_id": value} for value in event_ids])
    _check_deadline(deadline)
    found: list[dict[str, Any]] = []
    checked: dict[
        Any, tuple[Any, list[tuple[dict[str, Any], dict[str, Any]]], dict[str, Any], str] | None
    ] = {}
    with store.transaction() as db:
        for row in rows:
            _check_deadline(deadline)
            extra = row.get("extra", {})
            if (
                row.get("purpose") != "replanning"
                or row.get("replanning_experience_eligible") is not True
                or row.get("source_validation", {}).get("status") != "VALID"
                or not isinstance(row.get("ts"), (int, float))
                or not time.time() - 90 * 86400 <= row["ts"] <= time.time() + 60
            ):
                continue
            run_id = extra.get("run_id")
            if run_id not in checked:
                record = db.get(AgentRunRecord, run_id)
                try:
                    run = (
                        _run_source_adapter().validate_json(record.payload_json, strict=True)
                        if record
                        else None
                    )
                    if run is None or (run.run_id, run.user_id, run.status) != (
                        record.run_id,
                        record.user_id,
                        record.status,
                    ):
                        raise ValueError("replanning source identity changed")
                    if (
                        run.status not in AGENT_TERMINAL_STATES
                        or scope_for(
                            {
                                "user_id": run.user_id,
                                "tenant_id": tenant_id_of_run(run),
                                "mod_id": mod_id_of_run(run),
                            }
                        )
                        != scope
                    ):
                        raise ValueError("replanning source scope changed")
                    decisions = _replanning_decisions(run)
                except (ValidationError, ValueError):
                    checked[run_id] = None
                    continue
                checked[run_id] = (
                    run,
                    decisions,
                    _independent_run_outcome(run),
                    digest(json.loads(record.payload_json)),
                )
            cached = checked[run_id]
            if cached is None:
                continue
            run, decisions, outcome, source_digest = cached
            matched = next(
                (
                    pair
                    for pair in decisions
                    if pair[0]["decision_id"] == extra.get("decision_event_id")
                ),
                None,
            )
            if matched is None or source_digest != extra.get("source_payload_sha256"):
                continue
            decision, proposal = matched
            expected = _replanning_experience(
                run,
                decision,
                proposal,
                verified=outcome["verified"],
                failed=outcome["failed"],
                evidence_sha256=outcome["evidence_sha256"],
                store=store,
                deadline=deadline,
            )
            if (
                extra.get("replanning_experience") == expected
                and extra.get("evidence_sha256") == outcome["evidence_sha256"]
                and extra.get("input_sha256") == decision["goal_contract_digest"]
                and extra.get("before_state_sha256") == digest(decision["before_state"])
                and extra.get("task_id") == decision["task_id"]
                and extra.get("root_run_id") == decision["root_run_id"]
                and extra.get("host_event_id") == decision["event_id"]
                and extra.get("feature_schema") == decision["feature_schema"]
                and row.get("action") == decision["selected_strategy"]
                and row.get("features") == decision["features"]
                and row.get("reward") is None
                and row.get("success") is expected["local_outcome"]["success"]
            ):
                found.append(row)
    return found


def recall_replanning_experiences(
    *,
    user_id: str,
    tenant_id: str,
    mod_id: str,
    allowed_actions: set[str] | set[tuple[str, str]] | list[str] | None,
    limit: int = 3,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """Use current permissions and revocable SQL evidence for structural planning advice."""
    if not user_id or allowed_actions is None:
        return []
    actions = {
        ".".join(action) if isinstance(action, tuple) else action for action in allowed_actions
    }
    scope = scope_for({"user_id": user_id, "tenant_id": tenant_id, "mod_id": mod_id})
    from app.application.neuro_learning import get_learning_store

    _check_deadline(deadline)
    store = get_learning_store()
    samples = store.replanning_samples(scope)
    rows = verify_replanning_sources(
        scope=scope,
        event_ids=[row["event_id"] for row in samples],
        store=store,
        deadline=deadline,
    )
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in reversed(rows):
        _check_deadline(deadline)
        projection = row["extra"]["replanning_experience"]
        if (
            type(projection["root_outcome"]["success"]) is not bool
            or not set(projection["required_actions"]) <= actions
        ):
            continue
        decision = projection["decision"]
        key = digest(
            [row["action"], decision["before_state"]["counts"], projection["required_actions"]]
        )
        groups.setdefault(key, []).append(row)
    found = []
    for group in groups.values():
        row = group[0]
        projection = row["extra"]["replanning_experience"]
        decision = projection["decision"]
        outcomes = {
            item["extra"]["replanning_experience"]["root_outcome"]["success"] for item in group
        }
        found.append(
            {
                "source_event_id": row["event_id"],
                "source": "verified_replanning_sql_readback",
                "decision_id": decision["decision_id"],
                "strategy": row["action"],
                "plan_digest": decision["after_plan_digest"],
                "before_counts": decision["before_state"]["counts"],
                "root_outcome": projection["root_outcome"],
                "local_outcome": projection["local_outcome"],
                "accounting": projection["accounting"],
                "credit_assignment": projection["credit_assignment"],
                "evidence_level": "FACT",
                "interpretation": projection["interpretation"],
                "conflict_status": "mixed_observed_outcomes"
                if len(outcomes) > 1
                else "no_conflict_in_bounded_window",
                "supporting_source_ids": [item["event_id"] for item in group],
                "permission_granted": False,
                "training_eligible": False,
                "applicability_verified": False,
            }
        )
        if len(found) >= max(1, min(limit, 20)):
            break
    return found
