"""Evidence-labelled candidate projections; no dispatch, model calls or publication.

The caller supplies current authorized ToolActionSpecs and a validated graph.
These projections describe a proposal, never grant execution authority or turn
an estimate, schema check or previous result into a successful new experiment.
"""

from __future__ import annotations

import copy
from collections import Counter
from typing import Any

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.plan_revision import PlanRevision, PlanRevisionError
from app.application.agent_orchestrator.result_verification import (
    latest_step_call,
    summarize_verification,
    verified_effect_receipt,
)
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.application.workflow.workflow_types import PlanGraph, step_plan_nodes
from app.domain.task_lifecycle.results import execution_result_outcome_unknown


def _integer(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise PlanRevisionError("strategy_estimate_invalid", f"Invalid {label}")
    return value


def _evidence(run: AgentRun, identities: list[str]) -> list[ToolCall]:
    if (
        not isinstance(identities, list)
        or any(not isinstance(identity, str) or not identity for identity in identities)
        or len(set(identities)) != len(identities)
    ):
        raise PlanRevisionError("strategy_evidence_invalid", "Evidence identities must be unique")
    result = []
    for identity in identities:
        calls = [call for call in run.tool_calls if call.call_id == identity]
        if len(calls) != 1:
            raise PlanRevisionError("strategy_evidence_invalid", "Evidence is not an original call")
        call = calls[0]
        steps = [step for step in run.steps if step.step_id == call.step_id]
        if (
            len(steps) != 1
            or latest_step_call(run, steps[0]) is not call
            or not verified_effect_receipt(run, steps[0])
        ):
            raise PlanRevisionError(
                "strategy_evidence_unverified", "Evidence lacks an unchanged independent receipt"
            )
        result.append(call)
    return result


def _duration(graph: PlanGraph, evidence: list[ToolCall]) -> dict[str, Any]:
    ordered, error = step_plan_nodes(graph)
    if error:
        raise PlanRevisionError("invalid_plan", error)
    observed = {}
    for node in ordered:
        matches = [
            call
            for call in evidence
            if (call.node_id, call.tool_id, call.action, call.params)
            == (node.node_id, node.tool_id, node.action, node.params)
            and call.started_at
            and call.finished_at
            and type(call.duration_ms) is int
            and call.duration_ms >= 0
        ]
        if len(matches) == 1:
            observed[node.node_id] = matches[0].duration_ms
    unknown = sorted(node.node_id for node in ordered if node.node_id not in observed)
    # A branch choice is an environmental observation, not known from the DAG.
    routed = any(node.next or node.branches for node in ordered)
    critical: dict[str, int] = {}
    if not unknown and not routed:
        for node in ordered:
            critical[node.node_id] = observed[node.node_id] + max(
                (critical[source] for source in node.depends_on), default=0
            )
    return {
        "observed_critical_path_ms": max(critical.values(), default=0) if critical else None,
        "source": "bound_original_receipt_durations" if critical else "unknown",
        "unknown_node_ids": unknown,
        "routing_observation_required": routed,
        "predicts_future_duration": False,
    }


def _coverage(run: AgentRun, revision: PlanRevision) -> dict[str, Any]:
    original = run.metadata.get("plan") or {}
    contracts = (original.get("metadata") or {}).get("node_contracts") or {}
    identities = {node.get("node_id") for node in original.get("nodes", [])}
    checks = []
    for identity, group in revision.replacements.items():
        prior = contracts.get(identity) or {}
        expected = set(prior.get("goal_refs") or [identity])
        required = set(prior.get("acceptance") or [])
        claims = [revision.contracts[node] for node in group]
        covered = {value for contract in claims for value in contract.goal_refs}
        acceptance = {value for contract in claims for value in contract.acceptance}
        checks.append(
            {
                "replaced_node_id": identity,
                "frozen_goal_refs": sorted(expected),
                "claimed_goal_refs": sorted(covered),
                "missing_acceptance": sorted(required - acceptance),
                "contract_coverage_preserved": identity in identities
                and covered == expected
                and required <= acceptance,
            }
        )
    return {
        "frozen_contracts_preserved": bool(checks)
        and all(row["contract_coverage_preserved"] for row in checks),
        "checks": checks,
        "semantic_goal_coverage": "model_claim_requires_independent_goal_verification",
        "business_benefit": "unknown",
        "dependency_validation": "performed_by_revision_validator",
    }


def _host_evidence(run: AgentRun, revision: PlanRevision, rows: list[dict] | None) -> list[dict]:
    """Accept only scoped host projections; original verification stays in its run."""
    if rows is None:
        return []
    if not isinstance(rows, list) or len(rows) > 160:
        raise PlanRevisionError("strategy_evidence_invalid", "Invalid host evidence")
    result, seen = [], set()
    expected = (
        (run.metadata.get("runtime_context") or {}).get("parent_run_id"),
        run.user_id,
        tenant_id_of_run(run),
        mod_id_of_run(run),
    )
    for raw in rows:
        if (
            not isinstance(raw, dict)
            or raw.get("protocol") != "strategy_evidence.v1"
            or tuple(raw.get(key) for key in ("parent_run_id", "owner_id", "tenant_id", "mod_id"))
            != expected
            or not expected[0]
            or raw.get("business_effect_verified") is not False
            or raw.get("proves_candidate_execution") is not False
            or raw.get("source_digest")
            != canonical_hash({key: value for key, value in raw.items() if key != "source_digest"})
            or raw.get("source_digest") in seen
            or (raw.get("source"), raw.get("verification_level"))
            not in {
                ("original_parent_read_only", "independent_readback"),
                ("original_parent_read_only", "contract_checked_observation"),
                ("native_elt_preview", "native_preview"),
                ("owned_workbook_plan_review", "native_static_review"),
            }
        ):
            raise PlanRevisionError(
                "strategy_evidence_invalid", "Host evidence scope or digest changed"
            )
        seen.add(raw["source_digest"])
        row = copy.deepcopy(raw)
        row["matching_node_ids"] = [
            node.node_id
            for node in revision.nodes
            if (node.tool_id, node.action, canonical_hash(node.params))
            == (raw.get("tool_id"), raw.get("action"), raw.get("input_sha256"))
        ]
        result.append(row)
    return result


def _resources(run: AgentRun, risks: list[dict], facts: dict | None) -> dict:
    result = {
        "status": "unknown",
        "reason": "no_authoritative_capacity_and_scheduling_facts",
        "solver_executed": False,
        "schedule_guaranteed": False,
        "reservation_created": False,
    }
    if facts is None:
        return result
    if (
        not isinstance(facts, dict)
        or facts.get("protocol") != "strategy_resources.v1"
        or facts.get("scope") != "current_process"
        or facts.get("tenant_id") != tenant_id_of_run(run)
        or facts.get("reservation_created") is not False
    ):
        raise PlanRevisionError("strategy_resource_invalid", "Invalid runtime capacity observation")
    dispatcher, slots = facts.get("dispatcher") or {}, facts.get("tool_slots") or {}
    available = []
    if dispatcher.get("status") == "observed":
        available.append(
            bool(dispatcher.get("running"))
            and _integer(dispatcher.get("active_count"), "active workers")
            < _integer(dispatcher.get("max_workers"), "worker limit")
        )
    if slots.get("status") == "observed":
        for prefix in ("global", "tenant"):
            available.append(
                _integer(slots.get(prefix + "_active"), "active tools")
                < _integer(slots.get(prefix + "_limit"), "tool limit")
            )
    return {
        **result,
        "status": "observed" if len(available) == 3 else "partially_observed",
        "reason": "process_local_capacity_snapshot",
        "observed_admission": "busy"
        if available and not all(available)
        else "available_now"
        if len(available) == 3
        else "unknown",
        "scope": "one_original_child_worker_and_tool_slot",
        "facts": copy.deepcopy(facts),
        "unverified_named_resources": sorted(
            {value for row in risks for value in row["claimed_exclusive_resources"]}
        ),
        "future_availability": "unknown",
    }


def assess_candidate(
    run: AgentRun,
    revision: PlanRevision,
    graph: PlanGraph,
    specs: dict[str, ToolActionSpecV2],
    evidence_call_ids: list[str],
    success_probability: float | None = None,
    *,
    host_probe_evidence: list[dict] | None = None,
    resource_facts: dict | None = None,
) -> dict[str, Any]:
    """Read existing evidence and current contracts without executing a candidate."""
    if success_probability is not None and (
        type(success_probability) not in (int, float) or not 0 <= success_probability <= 1
    ):
        raise PlanRevisionError("strategy_estimate_invalid", "Invalid success probability")
    if set(specs) != {node.node_id for node in revision.nodes}:
        raise PlanRevisionError("strategy_spec_invalid", "Every replacement needs a current spec")
    evidence = _evidence(run, evidence_call_ids)
    probes = _host_evidence(run, revision, host_probe_evidence)
    catalog_cost, timeouts, risks = 0, {}, []
    policy_approvals = set(graph.metadata.get("approval_required_node_ids") or [])
    for node in revision.nodes:
        spec = specs[node.node_id]
        if (spec.tool_id, spec.action) != (node.tool_id, node.action):
            raise PlanRevisionError("strategy_spec_invalid", "Candidate action and spec differ")
        catalog_cost += _integer(spec.cost_units, "catalog cost")
        timeouts[node.node_id] = _integer(spec.timeout_seconds, "tool timeout") * 1000
        read_only = spec.is_read_only_call(node.params)
        contract = revision.contracts[node.node_id]
        risks.append(
            {
                "node_id": node.node_id,
                "tool_id": spec.tool_id,
                "action": spec.action,
                "schema_digest": spec.schema_digest,
                "permission": spec.permission,
                "catalog_risk": spec.risk,
                "idempotent": spec.idempotent,
                "read_only": read_only,
                "may_write": not read_only,
                "approval_review_required": node.node_id in policy_approvals
                or spec.risk != "low"
                or not read_only,
                "claimed_reads": sorted(set(contract.reads)),
                "claimed_writes": sorted(set(contract.writes)),
                "claimed_exclusive_resources": sorted(set(contract.exclusive_resources)),
                "reversibility": "unknown",
            }
        )
    model_cost = _integer(revision.estimated_cost_units, "proposed cost")
    model_duration = _integer(revision.estimated_duration_ms, "proposed duration")
    result = {
        "protocol": "strategy_assessment.v1",
        "cost": {
            "catalog_lower_bound_units": catalog_cost,
            "model_estimate_units": model_cost,
            "admission_estimate_units": max(catalog_cost, model_cost),
            "sources": ["catalog_lower_bound", "model_estimate"],
            "actual_cost_units": None,
            "includes_future_model_spend": False,
        },
        "duration": {
            **_duration(graph, evidence),
            "model_estimate_ms": model_duration or None,
            "model_estimate_source": "model_estimate" if model_duration else "unknown",
            "timeout_upper_bounds_ms": timeouts,
            "timeout_scope": "per_tool_attempt_excluding_queue_retries_and_model_work",
            "expected_duration_ms": None,
        },
        "success_probability": {
            "value": success_probability,
            "source": "model_estimate" if success_probability is not None else "unknown",
            "calibrated": False,
            "sample_count": 0,
            "measured_success_rate": None,
        },
        "risk": {"nodes": risks, "authorization": "recheck_at_submission_and_dispatch"},
        "coverage": _coverage(run, revision),
        "resource_feasibility": _resources(run, risks, resource_facts),
        "evidence": [
            {
                "call_id": call.call_id,
                "node_id": call.node_id,
                "input_sha256": canonical_hash(call.params),
                "output_sha256": call.metadata["verification_output_sha256"],
                "report_sha256": call.metadata["verification"]["report_sha256"],
                "source": "original_independent_receipt",
                "proves_candidate_execution": False,
            }
            for call in sorted(evidence, key=lambda row: row.call_id)
        ]
        + probes,
        "preview": {
            "execution_status": "not_run",
            "business_effects_created": False,
            "native_preview_call_ids": [
                row["parent_call_id"]
                for row in probes
                if row["verification_level"] == "native_preview"
            ],
            "statically_reviewed_node_ids": sorted(
                {
                    node
                    for row in probes
                    if row["verification_level"] == "native_static_review"
                    for node in row["matching_node_ids"]
                }
            ),
            "qualification": "supporting_observations_do_not_prove_candidate_success",
        },
        "uncertainty": [
            "semantic_feasibility_requires_independent_evaluation",
            "future_resource_capacity_and_named_resources_unverified",
            "future_cost_duration_and_success_not_measured",
        ],
    }
    result["assessment_digest"] = canonical_hash(result)
    return result


def candidate_quality(run: AgentRun) -> dict[str, Any]:
    """Project a caller-read SQL snapshot; never infer calibration or policy gain."""
    ledger = run.metadata.get("strategy_candidates") or {}
    state = run.metadata.get("plan_revision") or {}
    counts: Counter[str] = Counter(total=0, viable=0, rejected=0, stale=0, pending=0, committed=0)
    candidates, results, batches = {}, {}, ledger.get("batches", [])
    if not isinstance(batches, list):
        raise PlanRevisionError("strategy_ledger_invalid", "Candidate batches must be a list")
    for batch in batches:
        for candidate in batch.get("candidates", []):
            key = (batch["batch_id"], candidate["candidate_id"])
            if key in candidates:
                raise PlanRevisionError("strategy_ledger_invalid", "Duplicate candidate identity")
            candidates[key] = (batch, candidate)
        for result in batch.get("results") or []:
            key = (batch["batch_id"], result["candidate_id"])
            if key not in candidates or key in results:
                raise PlanRevisionError("strategy_ledger_invalid", "Unbound candidate assessment")
            results[key] = result
    links, committed = [], set()
    for row in state.get("history") or []:
        selection = row.get("selected_strategy") or {}
        key = (selection.get("batch_id"), selection.get("candidate_id"))
        pair = candidates.get(key)
        if pair is None:
            continue
        batch, candidate = pair
        if (
            row.get("base_version") != batch.get("base_version")
            or row.get("proposal") != candidate.get("revision")
            or selection.get("candidate_digest") != canonical_hash(candidate)
            or selection.get("context_digest") != batch.get("context_digest")
            or results.get(key, {}).get("status") != "viable"
        ):
            continue
        committed.add(key)
        links.append(
            {"batch_id": key[0], "candidate_id": key[1], "plan_version": row.get("version")}
        )
    for key, (batch, _candidate) in candidates.items():
        counts["total"] += 1
        status = results.get(key, {}).get("status", "pending")
        if key in committed:
            counts["committed"] += 1
        elif status == "rejected":
            counts["rejected"] += 1
        elif batch.get("base_version") != state.get("version", 0) or status == "stale":
            counts["stale"] += 1
        elif status in {"viable", "pending"}:
            counts[status] += 1
        else:
            raise PlanRevisionError("strategy_ledger_invalid", "Unknown candidate status")
    unknown = any(
        call.status == "running"
        or execution_result_outcome_unknown(call.output, include_execution=True)
        for call in run.tool_calls
    )
    current = [link for link in links if link["plan_version"] == state.get("version", 0)]
    replacement_ids = {
        node["node_id"]
        for link in current
        for node in candidates[(link["batch_id"], link["candidate_id"])][1]["revision"]["nodes"]
    }
    verified_calls = [
        call.call_id
        for step in run.steps
        if step.node_id in replacement_ids
        and verified_effect_receipt(run, step)
        and (call := latest_step_call(run, step)) is not None
    ]
    report = summarize_verification(run)
    outcome = (
        "unknown"
        if unknown
        else "verified_local_effect"
        if run.status == "completed" and report["accepted"] and verified_calls
        else "unverified"
        if run.status == "completed"
        else "failed"
        if run.status == "failed"
        else "pending"
    )
    result = {
        "protocol": "strategy_quality.v1",
        "run_id": run.run_id,
        "counts": dict(counts),
        "revision_links": links,
        "observed_outcome": outcome,
        "verified_replacement_call_ids": sorted(verified_calls),
        "ledger_digest": canonical_hash(ledger),
        "current_preconditions": "not_revalidated_by_quality_projection",
        "calibration": "unavailable",
        "policy_improvement": "not_evaluated",
        "automatically_applied": False,
    }
    result["projection_digest"] = canonical_hash(result)
    return result
