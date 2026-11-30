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


def _replanning_decisions(run) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Validate original host revision receipts, never reconstruct choices after outcomes."""
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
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
            or decision.get("root_run_id") != task_context_of(run)["root_run_id"]
            or decision.get("task_id") != task_context_of(run)["task_id"]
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


def _replanning_experience(
    run,
    decision: dict[str, Any],
    proposal: dict[str, Any],
    *,
    verified: bool,
    failed: bool,
    evidence_sha256: str,
) -> dict[str, Any]:
    """Root results are context; no repeated terminal reward is assigned to revisions."""
    from app.domain.task_lifecycle.replanning import replanning_summary

    accounting = replanning_summary(run)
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
        "local_outcome": {"status": "unavailable", "success": None, "evidence_sha256": None},
        "credit_assignment": "independent_local_attribution_unavailable",
        "training_eligible": False,
        "behavior_probability": None,
        "reward": None,
        "accounting": {
            "root_total_cost_units": accounting["root_total_cost_units"],
            "root_active_seconds": accounting["root_active_seconds"],
            "revision_interval": accounting["decisions"].get(decision["decision_id"]),
        },
        "observed_at": run.updated_at,
        "interpretation": "observed_strategy_and_root_result_not_causal_revision_credit",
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
                    "success": None,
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


def verify_replanning_sources(*, scope: str, event_ids: list[str]) -> list[dict[str, Any]]:
    """Resolve review/training references to current scoped host evidence, not caller labels."""
    from pydantic import ValidationError

    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.neuro_learning import (
        _independent_run_outcome,
        _run_source_adapter,
        get_learning_store,
    )

    store = get_learning_store()
    rows = store.refresh_samples(scope, [{"event_id": value} for value in event_ids])
    found, checked = [], {}
    with store.transaction() as db:
        for row in rows:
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
            if checked[run_id] is None:
                continue
            run, decisions, outcome, source_digest = checked[run_id]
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
            )
            if (
                extra.get("replanning_experience") == expected
                and extra.get("evidence_sha256") == outcome["evidence_sha256"]
                and extra.get("input_sha256") == decision["goal_contract_digest"]
                and extra.get("before_state_sha256") == digest(decision["before_state"])
                and row.get("action") == decision["selected_strategy"]
                and row.get("features") == decision["features"]
                and row.get("reward") is None
                and row.get("success") is None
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
) -> list[dict[str, Any]]:
    """Use current permissions and revocable SQL evidence for structural planning advice."""
    if not user_id or allowed_actions is None:
        return []
    actions = {
        ".".join(action) if isinstance(action, tuple) else action for action in allowed_actions
    }
    scope = scope_for({"user_id": user_id, "tenant_id": tenant_id, "mod_id": mod_id})
    from app.application.neuro_learning import get_learning_store

    samples = get_learning_store().replanning_samples(scope)
    rows = verify_replanning_sources(scope=scope, event_ids=[row["event_id"] for row in samples])
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in reversed(rows):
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
