"""Predeclared observations of the original goal review, never causal credit.

The original SQL writer additionally re-reads inventory and artifact sources.
No caller-supplied label, model estimate or root success grants eligibility.
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any, cast

from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    goal_answers,
    goal_evidence_snapshot,
    validate_goal_review,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest as digest,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    hierarchy_review_state,
    model_unsettled,
    receipt_verified,
)
from app.domain.task_lifecycle.goal_review_models import (
    VERIFIER_VERSION,
    goal_json_text,
    normalize_review_provenance,
    readonly_goal_response_text,
    review_obligations,
    unique_goal_json,
    validate_inventory_contract,
)
from app.domain.task_lifecycle.hierarchy import MAX_REVISIONS

LOCAL_OUTCOMES_KEY = "replanning_local_outcomes"
LOCAL_CONTRACT_PROTOCOL = "xcmax.replanning-local-contract.v1"
LOCAL_OBSERVATION_PROTOCOL = "xcmax.replanning-local-observation.v1"
LOCAL_RULES = {
    "version": "xcmax.replanning-local-outcome.v1",
    "goal_protocol": GOAL_PROTOCOL,
    "verifier_version": VERIFIER_VERSION,
    "scope": "predeclared_original_business_obligations_current_revision",
    "success": "all_selected_goals_satisfied_by_new_owned_receipts",
    "failure": "independent_unmet_goal_with_new_owned_settled_evidence",
    "unknown": "missing_pending_reused_superseded_vetoed_or_unattributable_evidence",
    "closure": "first_verified_local_observation_before_next_revision",
    "interpretation": "observed_local_outcome_not_causal_strategy_superiority",
}


def _finished(value: dict[str, Any], key: str) -> dict[str, Any]:
    return {**value, key: digest(value)}


def original_obligations(run: Any) -> list[dict[str, Any]]:
    """Expose exact original IDs and acceptance text, never inferred plan IDs."""
    try:
        validate_runtime_goal(run)
        contract = run.metadata["runtime_goal_contract"]
        validate_inventory_contract(contract)
        return copy.deepcopy(contract["obligations"]["goals"])
    except (KeyError, TypeError, ValueError):
        return []


def _rows(run: Any) -> list[dict[str, Any]]:
    runtime = run.metadata.get("xiaox_runtime") or {}
    calls = runtime.get("calls") or {}
    if not isinstance(calls, dict) or any(not isinstance(row, dict) for row in calls.values()):
        raise ValueError("original local calls are malformed")
    return [{"call_id": key, **call} for key, call in calls.items()]


def _scope_nodes(plan: dict, parent: str) -> list[str]:
    nodes, found = plan["nodes"], {parent}
    for _ in range(len(nodes)):
        children = {key for key, node in nodes.items() if node["parent_node_id"] in found}
        if children <= found:
            return sorted(found)
        found.update(children)
    raise ValueError("invalid local hierarchy scope")


def local_contract_for_revision(run: Any, plan: dict, proposal: dict, decision: dict) -> dict:
    """Freeze criteria in the original decision CAS; legacy plans remain executable."""
    base = {
        "protocol": LOCAL_CONTRACT_PROTOCOL,
        "rules_version": LOCAL_RULES["version"],
        "rules_sha256": digest(LOCAL_RULES),
        "verifier_version": VERIFIER_VERSION,
    }
    goals = {row["goal_id"]: row for row in original_obligations(run)}
    requirements = plan.get("requirements") or []
    if not goals or (
        len(requirements) != len(goals)
        or {row.get("requirement_id") for row in requirements} != goals.keys()
        or any(row.get("source") != goals[row["requirement_id"]]["source"] for row in requirements)
    ):
        return _finished(
            {
                **base,
                "status": "unavailable",
                "reason": "original_obligation_mapping_unavailable",
            },
            "sha256",
        )
    parent = proposal["parent_node_id"]
    covered = set(plan["nodes"][parent]["covers"])
    baseline: set[str] = set()
    report = run.metadata.get("runtime_goal_verification")
    job = run.metadata.get("runtime_goal_verification_task")
    if isinstance(report, dict) and isinstance(job, dict):
        try:
            review, _, _ = _review_basis(run, _rows(run), report, job, current=False)
            baseline.update(
                row["goal_id"] for row in review["goals"] if row["status"] == "satisfied"
            )
        except (KeyError, TypeError, ValueError):
            pass  # An unavailable old report cannot supply a completed baseline.
    for old in run.metadata.get("replanning_decisions") or []:
        observed = validated_local_outcome(run, old)
        if observed["success"] is True:
            baseline.update(observed["goal_ids"])
    selected = sorted(
        key
        for key in covered - baseline
        if key in goals and goals[key]["kind"] in {"read", "write"}
    )
    if not selected or not covered <= goals.keys():
        return _finished(
            {**base, "status": "unavailable", "reason": "new_original_business_scope_required"},
            "sha256",
        )
    nodes = _scope_nodes(plan, parent)
    contract = run.metadata["runtime_goal_contract"]
    return _finished(
        {
            **base,
            "status": "available",
            "run_id": run.run_id,
            "root_run_id": decision["root_run_id"],
            "decision_id": decision["decision_id"],
            "goal_contract_digest": contract["digest"],
            "inventory_sha256": contract["obligations"]["digest"],
            "answers_sha256": digest(goal_answers(run)),
            "goal_ids": selected,
            "obligation_sha256": {key: digest(goals[key]) for key in selected},
            "baseline_satisfied_goal_ids": sorted(baseline & covered),
            "parent_node_id": parent,
            "scope_node_ids": nodes,
            "scope_sha256": digest({key: plan["nodes"][key] for key in nodes}),
            "before_state_sha256": decision["before_state_sha256"],
            "after_version": decision["after_version"],
            "after_plan_digest": decision["after_plan_digest"],
            "existing_call_ids": sorted(decision["before_state"]["calls"]),
        },
        "sha256",
    )


def _event(run: Any, event_id: str, kind: str) -> tuple[int, Any]:
    matches = [
        (index, event)
        for index, event in enumerate(run.events, 1)
        if event.event_id == event_id and event.event_type == kind
    ]
    if len(matches) != 1:
        raise ValueError("original local observation event unavailable")
    return matches[0]


def _contract(run: Any, decision: dict) -> dict:
    value = decision.get("local_contract") or {}
    goals = {row["goal_id"]: row for row in original_obligations(run)}
    current = run.metadata.get("runtime_goal_contract") or {}
    if (
        not isinstance(value, dict)
        or decision not in (run.metadata.get("replanning_decisions") or [])
        or value.get("protocol") != LOCAL_CONTRACT_PROTOCOL
        or value.get("status") != "available"
        or value.get("sha256")
        != digest({key: item for key, item in value.items() if key != "sha256"})
        or value.get("rules_sha256") != digest(LOCAL_RULES)
        or value.get("verifier_version") != VERIFIER_VERSION
        or value.get("run_id") != run.run_id
        or value.get("root_run_id") != decision.get("root_run_id")
        or value.get("decision_id") != decision.get("decision_id")
        or value.get("goal_contract_digest") != current.get("digest")
        or value.get("inventory_sha256") != (current.get("obligations") or {}).get("digest")
        or value.get("answers_sha256") != digest(goal_answers(run))
        or value.get("before_state_sha256") != decision.get("before_state_sha256")
        or value.get("after_version") != decision.get("after_version")
        or value.get("after_plan_digest") != decision.get("after_plan_digest")
        or value.get("existing_call_ids") != sorted(decision["before_state"]["calls"])
        or not value.get("goal_ids")
        or len(set(value["goal_ids"])) != len(value["goal_ids"])
        or any(
            key not in goals or goals[key]["kind"] not in {"read", "write"}
            for key in value["goal_ids"]
        )
        or value.get("obligation_sha256") != {key: digest(goals[key]) for key in value["goal_ids"]}
    ):
        raise ValueError("local acceptance contract unavailable or changed")
    position, event = _event(run, decision["event_id"], "runtime.hierarchy.revised")
    if (
        position != decision["event_sequence"]
        or event.data.get("decision_sha256") != decision["decision_sha256"]
        or decision["decision_sha256"]
        != digest({key: item for key, item in decision.items() if key != "decision_sha256"})
        or event.data.get("plan_digest") != value["after_plan_digest"]
    ):
        raise ValueError("local acceptance lacks its original revision event")
    plan = run.metadata.get("runtime_hierarchy") or {}
    if plan.get("version") == value["after_version"] and (
        digest(plan) != value["after_plan_digest"]
        or _scope_nodes(plan, value["parent_node_id"]) != value["scope_node_ids"]
        or digest({key: plan["nodes"][key] for key in value["scope_node_ids"]})
        != value["scope_sha256"]
    ):
        raise ValueError("local scope differs from its original plan")
    return value


def _judgments(review: dict) -> dict:
    if (
        not isinstance(review, dict)
        or not isinstance(review.get("goals"), list)
        or any(not isinstance(row, dict) for row in review["goals"])
    ):
        raise ValueError("original reviewer supplied malformed judgments")
    keys = ("goal_id", "source_id", "source", "kind", "status", "evidence_ids")
    return {
        "goals": [{key: row.get(key) for key in keys} for row in review["goals"]],
        "violations": review.get("violations", []),
        "uncovered_sources": review.get("uncovered_sources", []),
        "feedback_disposition": review.get("feedback_disposition"),
    }


def _settled_model_call(run: Any, request_id: str, row: dict) -> dict:
    calls = [call for call in run.llm_calls if call.call_id == request_id]
    if len(calls) != 1:
        raise ValueError("original verifier call identity is not unique")
    call = calls[0]
    usage = row["usage"]
    if (
        call.status != "completed"
        or call.metadata.get("source") != "xiaox.model_gateway"
        or call.metadata.get("model_identity_verified") is not True
        or not row.get("model")
        or not row.get("usage_key")
        or call.metadata.get("usage_key") != row["usage_key"]
        or call.metadata.get("requested_model") != row["model"]
        or call.metadata.get("observed_model") != row.get("observed_model")
        or call.model != (row.get("observed_model") or row["model"])
        or call.provider_id != row.get("provider_id")
        or call.cost_units != row["cost_units"]
        or any(
            type(usage.get(key)) is not int or usage[key] < 0 or getattr(call, key) != usage[key]
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        )
    ):
        raise ValueError("original verifier model or settlement differs from its gateway record")
    return cast(dict[Any, Any], call.to_dict())


def _model_source(
    run: Any, report: dict, job: dict, *, pinned_request_id: str | None = None
) -> dict:
    """Match judgments to the original settled gateway response and call."""
    found = []
    requests = run.metadata.get("xiaox_runtime", {}).get("model_requests") or {}
    if not isinstance(requests, dict):
        raise ValueError("original model ledger is malformed")
    for request_id, row in requests.items():
        if pinned_request_id is not None and request_id != pinned_request_id:
            continue
        if not isinstance(row, dict):
            raise ValueError("original model request is malformed")
        raw = row.get("verification_response")
        if (
            row.get("state") != "completed"
            or row.get("purpose") != "verification"
            or row.get("verification_job_id") != job["job_id"]
            or row.get("verification_input_digest") != job["input_digest"]
            or row.get("verification_version") != VERIFIER_VERSION
            or row.get("model_identity_verified") is not True
            or not isinstance(raw, dict)
            or raw.get("status") != "completed"
            or row.get("verification_response_digest") != digest(raw)
            or not isinstance(row.get("usage"), dict)
            or type(row.get("cost_units")) is not int
            or row["cost_units"] < 0
            or not any(
                call.call_id == request_id and call.status == "completed" for call in run.llm_calls
            )
        ):
            continue
        try:
            settled_call = _settled_model_call(run, request_id, row)
            decoded = json.loads(
                goal_json_text(readonly_goal_response_text(raw)),
                object_pairs_hook=unique_goal_json,
            )
            decoded = normalize_review_provenance(decoded, run.metadata["runtime_goal_contract"])
            if _judgments(decoded) != _judgments(report["review"]):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        proof = {
            "request_id": request_id,
            "llm_call_sha256": digest(settled_call),
            **{
                key: row[key]
                for key in (
                    "verification_job_id",
                    "verification_input_digest",
                    "verification_version",
                    "verification_response_digest",
                    "usage",
                    "cost_units",
                    "model_identity_verified",
                )
            },
        }
        completed = [
            event
            for event in run.events
            if event.event_type == "runtime.model.completed"
            and event.data.get("request_id") == request_id
            and event.data.get("purpose") == "verification"
        ]
        if len(completed) == 1:
            proof["event_id"] = completed[0].event_id
            found.append(proof)
    if len(found) != 1:
        raise ValueError("independent local review lacks its original settled model response")
    return found[0]


def _review_basis(
    run: Any,
    rows: list[dict],
    report: dict,
    job: dict,
    *,
    current: bool,
    pinned_request_id: str | None = None,
) -> tuple[dict, dict, dict]:
    contract = run.metadata["runtime_goal_contract"]
    validate_runtime_goal(run)
    validate_inventory_contract(contract)
    snapshot = goal_evidence_snapshot(contract, rows, job["output"], goal_answers(run))
    identity = {
        "version": VERIFIER_VERSION,
        "protocol": GOAL_PROTOCOL,
        "run_id": run.run_id,
        "goal_digest": contract["digest"],
        "evidence_digest": snapshot["digest"],
        "response_digest": digest(job["output"]),
        "route_digest": job["route_digest"],
        **({"hierarchy_digest": job["hierarchy_digest"]} if "hierarchy_digest" in job else {}),
    }
    if (
        any(job.get(key) != value for key, value in identity.items())
        or job.get("input_digest") != digest(identity)
        or job.get("job_id") != "verify_" + digest(identity)
        or report.get("protocol") != GOAL_PROTOCOL
        or report.get("verifier_version") != VERIFIER_VERSION
        or report.get("status") not in {"verified", "needs_work"}
        or not (
            job.get("state") == report.get("status")
            or (
                report.get("status") == "needs_work"
                and job.get("state") == "blocked"
                and job.get("terminal_code") == "goal_verification_budget_exhausted"
            )
        )
        or type(job.get("finished_at")) not in (int, float)
        or not math.isfinite(job["finished_at"])
        or job["finished_at"] <= 0
        or type(job.get("attempts")) is not int
        or job["attempts"] < 1
        or report.get("accepted") is not (report.get("status") == "verified")
        or report.get("report_digest")
        != digest({key: value for key, value in report.items() if key != "report_digest"})
        or job.get("report_digest") != report["report_digest"]
        or any(
            report.get(key) != identity.get(key)
            for key in ("goal_digest", "evidence_digest", "response_digest", "hierarchy_digest")
        )
        or snapshot["conflicts"]
    ):
        raise ValueError("local review input or original report changed")
    if current:
        runtime = run.metadata.get("xiaox_runtime") or {}
        hierarchy = hierarchy_review_state(run.metadata, rows)
        if (
            rows != _rows(run)
            or run.metadata.get("runtime_goal_verification") != report
            or run.metadata.get("runtime_goal_verification_task") != job
            or job.get("generation") != runtime.get("generation")
            or model_unsettled(runtime)
            or not hierarchy
            or hierarchy.get("all_business_verified") is not True
            or hierarchy.get("hierarchy_digest") != report.get("hierarchy_digest")
        ):
            raise ValueError("local review is not the current original verification")
    review, errors = validate_goal_review(
        report.get("review"), contract, snapshot, job["output"], require_completion=False
    )
    if (
        errors
        or review["violations"]
        or review["uncovered_sources"]
        or review.get("feedback_disposition") == "blocking"
        or {row["goal_id"] for row in review["goals"]}
        != {row["goal_id"] for row in review_obligations(contract, goal_answers(run))}
    ):
        raise ValueError("original independent goal judgment is incomplete or vetoed")
    return review, snapshot, _model_source(run, report, job, pinned_request_id=pinned_request_id)


def _label(
    run: Any,
    decision: dict,
    contract: dict,
    rows: list[dict],
    report: dict,
    job: dict,
    *,
    current: bool,
    pinned_request_id: str | None = None,
) -> tuple[bool, list[str], dict]:
    if job.get("route_digest") != decision.get("runtime_config_sha256"):
        raise ValueError("local review changed the frozen model configuration")
    review, _, model = _review_basis(
        run, rows, report, job, current=current, pinned_request_id=pinned_request_id
    )
    owned = [
        row
        for row in rows
        if row["call_id"] not in contract["existing_call_ids"]
        and row.get("hierarchy_plan_version") == contract["after_version"]
        and row.get("goal_node_id") in contract["scope_node_ids"]
    ]
    if not owned or any(
        not receipt_verified(row)
        or row.get("reservation_state") != "settled"
        or row.get("reservation_units") != 0
        for row in owned
    ):
        raise ValueError("local receipts are absent, reused or unsettled")
    evidence = goal_evidence_snapshot(
        run.metadata["runtime_goal_contract"], owned, job["output"], goal_answers(run)
    )
    allowed = {row["evidence_id"] for row in evidence["evidence"]}
    selected = [row for row in review["goals"] if row["goal_id"] in contract["goal_ids"]]
    if any(
        not row["evidence_ids"]
        or not set(row["evidence_ids"]) <= allowed
        or row["status"] not in {"satisfied", "unmet"}
        for row in selected
    ):
        raise ValueError("local goal lacks exclusively new scoped execution evidence")
    used = sorted({item for row in selected for item in row["evidence_ids"]})
    for key, other in (run.metadata.get(LOCAL_OUTCOMES_KEY) or {}).items():
        if key != decision["decision_id"] and set(other.get("evidence_ids") or []) & set(used):
            raise ValueError("original local evidence already belongs to another decision")
    return all(row["status"] == "satisfied" for row in selected), used, model


def _unknown(decision: dict, reason: str) -> dict:
    contract = decision.get("local_contract") or {}
    if not isinstance(contract, dict):
        contract = {}
    return {
        "status": "unknown",
        "independent": False,
        "success": None,
        "action": decision.get("selected_strategy"),
        "decision_id": decision.get("decision_id"),
        "evidence_sha256": None,
        "contract_sha256": contract.get("sha256"),
        "goal_ids": list(contract.get("goal_ids") or []),
        "reason": reason,
    }


def _window(
    run: Any, decision: dict, verification_id: str, model: dict, *, report: dict, job: dict
) -> int:
    position, event = _event(run, verification_id, "runtime.goal.verified")
    model_position, _ = _event(run, model["event_id"], "runtime.model.completed")
    if (
        not decision["event_sequence"] < model_position < position
        or event.data.get("job_id") != model["verification_job_id"]
        or event.data.get("status") != report["status"]
        or event.data.get("attempt") != job["attempts"]
        or event.data.get("report_digest") != report["report_digest"]
        or any(
            decision["event_sequence"] < index <= position
            and row.event_type == "runtime.hierarchy.revised"
            for index, row in enumerate(run.events, 1)
        )
    ):
        raise ValueError("local revision was superseded before independent verification")
    return position


def seal_local_outcomes(run: Any, *, rows: list[dict], report: dict, job: dict) -> list[dict]:
    """Called only at the end of the original finish-verification SQL CAS."""
    results = []
    for decision in run.metadata.get("replanning_decisions") or []:
        if decision["decision_id"] in (run.metadata.get(LOCAL_OUTCOMES_KEY) or {}):
            results.append(validated_local_outcome(run, decision))
            continue
        try:
            contract = _contract(run, decision)
            plan = run.metadata.get("runtime_hierarchy") or {}
            if (
                plan.get("version") != contract["after_version"]
                or digest(plan) != contract["after_plan_digest"]
            ):
                raise ValueError("local revision has been superseded")
            success, evidence_ids, model = _label(
                run, decision, contract, rows, report, job, current=True
            )
            events = [
                event
                for event in run.events
                if event.event_type == "runtime.goal.verified"
                and event.data.get("job_id") == job["job_id"]
                and event.data.get("report_digest") == report["report_digest"]
            ]
            if len(events) != 1:
                raise ValueError("original verification commit event unavailable")
            _window(run, decision, events[0].event_id, model, report=report, job=job)
        except (KeyError, TypeError, ValueError) as exc:
            results.append(_unknown(decision, str(exc)))
            continue
        event = run.add_event(
            "runtime.replanning.local_observed", data={"decision_id": decision["decision_id"]}
        )
        observation = _finished(
            {
                "protocol": LOCAL_OBSERVATION_PROTOCOL,
                "decision_id": decision["decision_id"],
                "decision_sha256": decision["decision_sha256"],
                "contract_sha256": contract["sha256"],
                "success": success,
                "evidence_ids": evidence_ids,
                "verification_event_id": events[0].event_id,
                "model_source": model,
                "report": copy.deepcopy(report),
                "job": copy.deepcopy(job),
                "receipt_manifest": {row["call_id"]: digest(row) for row in rows},
                "event_id": event.event_id,
            },
            "sha256",
        )
        event.data["observation_sha256"] = observation["sha256"]
        run.metadata.setdefault(LOCAL_OUTCOMES_KEY, {})[decision["decision_id"]] = observation
        results.append(validated_local_outcome(run, decision))
    return results


def validated_local_outcome(run: Any, decision: dict) -> dict:
    """Re-evaluate original facts; hashes and asserted labels alone are insufficient."""
    try:
        contract = _contract(run, decision)
        observed = (run.metadata.get(LOCAL_OUTCOMES_KEY) or {}).get(decision["decision_id"])
        if not isinstance(observed, dict):
            raise ValueError("local independent observation unavailable")
        if (
            observed.get("protocol") != LOCAL_OBSERVATION_PROTOCOL
            or observed.get("sha256")
            != digest({key: value for key, value in observed.items() if key != "sha256"})
            or observed.get("decision_sha256") != decision["decision_sha256"]
            or observed.get("contract_sha256") != contract["sha256"]
            or type(observed.get("success")) is not bool
        ):
            raise ValueError("local observation identity changed")
        manifest = observed["receipt_manifest"]
        rows = [row for row in _rows(run) if row["call_id"] in manifest]
        if {row["call_id"]: digest(row) for row in rows} != manifest:
            raise ValueError("original local receipt source changed")
        success, evidence_ids, model = _label(
            run,
            decision,
            contract,
            rows,
            observed["report"],
            observed["job"],
            current=False,
            pinned_request_id=observed["model_source"]["request_id"],
        )
        position = _window(
            run,
            decision,
            observed["verification_event_id"],
            model,
            report=observed["report"],
            job=observed["job"],
        )
        sealed_position, event = _event(
            run, observed["event_id"], "runtime.replanning.local_observed"
        )
        _, verification = _event(run, observed["verification_event_id"], "runtime.goal.verified")
        if (
            success is not observed["success"]
            or evidence_ids != observed["evidence_ids"]
            or model != observed["model_source"]
            or verification.data.get("report_digest") != observed["report"]["report_digest"]
            or sealed_position <= position
            or any(
                decision["event_sequence"] < index <= sealed_position
                and row.event_type == "runtime.hierarchy.revised"
                for index, row in enumerate(run.events, 1)
            )
            or any(
                event.data.get(key) != value
                for key, value in {
                    "decision_id": decision["decision_id"],
                    "observation_sha256": observed["sha256"],
                }.items()
            )
        ):
            raise ValueError("local outcome differs from its original verification")
        return {
            "status": "verified",
            "independent": True,
            "success": success,
            "action": decision["selected_strategy"],
            "decision_id": decision["decision_id"],
            "evidence_sha256": observed["sha256"],
            "contract_sha256": contract["sha256"],
            "goal_ids": list(contract["goal_ids"]),
            "reason": "original_local_goal_review",
        }
    except (KeyError, TypeError, ValueError) as exc:
        return _unknown(decision, str(exc))


def preserve_local_outcomes(run: Any, previous: Any, *, cas: bool) -> None:
    """Only an original verification CAS may append; stale saves cannot overwrite."""
    old = (previous.metadata.get(LOCAL_OUTCOMES_KEY) or {}) if previous else {}
    incoming = run.metadata.get(LOCAL_OUTCOMES_KEY) or {}
    if not cas:
        if old:
            run.metadata[LOCAL_OUTCOMES_KEY] = copy.deepcopy(old)
        else:
            run.metadata.pop(LOCAL_OUTCOMES_KEY, None)
        return
    if (
        not isinstance(incoming, dict)
        or len(incoming) > MAX_REVISIONS
        or any(incoming.get(key) != value for key, value in old.items())
    ):
        raise ValueError("original local observations cannot change")
    old_events = {event.event_id for event in previous.events} if previous else set()
    additions = incoming.keys() - old.keys()
    events = {
        event.event_id
        for event in run.events
        if event.event_type == "runtime.replanning.local_observed"
        and event.event_id not in old_events
    }
    if events != {incoming[key].get("event_id") for key in additions}:
        raise ValueError("local observations require their original append events")
    for key in additions:
        decision: dict[str, Any] = next(
            (
                row
                for row in run.metadata.get("replanning_decisions") or []
                if row["decision_id"] == key
            ),
            {},
        )
        observed = incoming[key]
        previous_job = (
            (previous.metadata.get("runtime_goal_verification_task") or {}) if previous else {}
        )
        if (
            previous is None
            or previous_job.get("state") != "running"
            or previous_job.get("job_id") != observed.get("job", {}).get("job_id")
            or previous_job.get("generation") != observed.get("job", {}).get("generation")
            or observed.get("event_id") in old_events
            or observed.get("verification_event_id") in old_events
            or observed.get("report") != run.metadata.get("runtime_goal_verification")
            or observed.get("job") != run.metadata.get("runtime_goal_verification_task")
            or validated_local_outcome(run, decision)["status"] != "verified"
        ):
            raise ValueError("local observations require the original verification CAS")
        _review_basis(run, _rows(run), observed["report"], observed["job"], current=True)
