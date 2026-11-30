"""Frozen local goal projections with controlled original receipts, not model efficacy."""

from __future__ import annotations

import copy
import time

import pytest

from app.application.agent_orchestrator.run_models import AgentRun, LLMCall
from app.application.agent_runtime.goal_verification_task import _identity
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    build_goal_contract,
    goal_answers,
    goal_evidence_snapshot,
)
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest as digest,
)
from app.domain.task_lifecycle.goal_review_models import VERIFIER_VERSION
from app.domain.task_lifecycle.hierarchy import HierarchyError, HierarchyRevision, revise_hierarchy
from app.domain.task_lifecycle.replanning import (
    DECISIONS_KEY,
    preserve_replanning_evidence,
    record_replanning_decision,
)
from app.domain.task_lifecycle.replanning_outcomes import (
    LOCAL_OUTCOMES_KEY,
    original_obligations,
    seal_local_outcomes,
    validated_local_outcome,
)
from tests.fixtures.xiaox_goal_review import freeze_inventory, receipt, response, review


def _run():
    run = AgentRun("owner", "查询first", status="running")
    run.metadata.update(
        runtime_context={"user_id": "owner", "tenant_id": "tenant"},
        xiaox_runtime={"generation": 1, "runtime_config": {}, "calls": {}},
    )
    contract = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    freeze_inventory(run, [{"source": run.message, "kind": "read"}])
    return run


def _revise(run, *, legacy=False, another=False):
    previous = run.metadata.get("runtime_hierarchy")
    goals = original_obligations(run)
    ids = ["original"] if legacy else [row["goal_id"] for row in goals]
    node = {
        "node_id": "inspect",
        "goal": "核对第一项实际业务结果",
        "kind": "atomic",
        "covers": ids,
        "capability": {"tool_id": "products", "action": "query", "schema_digest": "a" * 64},
    }
    proposal = {
        "expected_version": (previous or {}).get("version", 0),
        "reason": "Follow the original obligations and current receipts",
        "strategy": "direct",
        "nodes": [node],
    }
    if another:
        proposal["nodes"].append({**node, "node_id": "followup", "goal": "核对尚未执行的后续事实"})
    if not previous and not legacy:
        proposal["requirements"] = [
            {"requirement_id": row["goal_id"], "source": row["source"]} for row in goals
        ]
    proposal = HierarchyRevision.model_validate(proposal).model_dump(mode="json")
    plan = revise_hierarchy(
        previous,
        proposal,
        original_goal=run.message,
        calls=run.metadata["xiaox_runtime"]["calls"],
        original_obligations=goals,
    )
    plan.update(
        owner_run_id=run.run_id,
        root_run_id=run.run_id,
        goal_contract_digest=run.metadata["runtime_goal_contract"]["digest"],
    )
    run.metadata["runtime_hierarchy"] = plan
    event = run.add_event(
        "runtime.hierarchy.revised",
        data={"proposal": proposal, "plan_digest": digest(plan)},
    )
    record_replanning_decision(run, previous, plan, proposal, event)
    return run.metadata[DECISIONS_KEY][-1]


def _business_receipt(run, *, name="first", node="inspect"):
    row = receipt(name)
    row.update(
        goal_node_id=node,
        hierarchy_parent_node_id="root",
        hierarchy_plan_version=run.metadata["runtime_hierarchy"]["version"],
        reservation_state="settled",
        reservation_units=0,
        accounted_cost_units=0,
    )
    run.metadata["xiaox_runtime"]["calls"][row["call_id"]] = row
    return row


def _review(run, *, outcome="satisfied", veto=False, omit=False):
    """Use original job identity and a controlled settled gateway response."""
    rows = [{"call_id": key, **row} for key, row in run.metadata["xiaox_runtime"]["calls"].items()]
    output = "已核对本次查询的实际回执。"
    job = {
        **_identity(run, rows, output),
        "output": output,
        "generation": 1,
        "state": "running",
        "attempts": 1,
    }
    run.metadata["runtime_goal_verification_task"] = job
    original = original_obligations(run)[0]
    judgment = {
        **{key: original[key] for key in ("goal_id", "source_id", "source", "kind")},
        "status": outcome,
        "evidence_ids": ["child-first"],
        "reason": "Controlled independent judgment on the original receipt",
    }
    assessment = review(
        *([] if omit else [judgment]),
        feedback="An independent veto" if veto else "",
        feedback_disposition="blocking" if veto else "none",
    )
    raw = response(assessment)
    request_id = "fixture_verifier"
    usage = {"prompt_tokens": 20, "completion_tokens": 20, "total_tokens": 40}
    model = {
        "state": "completed",
        "purpose": "verification",
        "verification_job_id": job["job_id"],
        "verification_input_digest": job["input_digest"],
        "verification_version": VERIFIER_VERSION,
        "model_identity_verified": True,
        "provider_id": "fixture",
        "model": "fixture-model",
        "observed_model": "fixture-model",
        "usage_key": "fixture-usage",
        "verification_response": raw,
        "verification_response_digest": digest(raw),
        "usage": usage,
        "cost_units": 1,
    }
    run.metadata["xiaox_runtime"]["model_requests"][request_id] = model
    run.llm_calls.append(
        LLMCall(
            call_id=request_id,
            provider_id=model["provider_id"],
            model=model["model"],
            status="completed",
            cost_units=1,
            **usage,
            metadata={
                "source": "xiaox.model_gateway",
                "model_identity_verified": True,
                "usage_key": model["usage_key"],
                "requested_model": model["model"],
                "observed_model": model["observed_model"],
            },
        )
    )
    run.add_event(
        "runtime.model.completed", data={"request_id": request_id, "purpose": "verification"}
    )
    previous = copy.deepcopy(run)
    snapshot = goal_evidence_snapshot(
        run.metadata["runtime_goal_contract"], rows, output, goal_answers(run)
    )
    accepted = outcome == "satisfied" and not veto and not omit
    body = {
        "protocol": GOAL_PROTOCOL,
        "verifier_version": VERIFIER_VERSION,
        "goal_digest": job["goal_digest"],
        "evidence_digest": snapshot["digest"],
        "response_digest": digest(output),
        "hierarchy_digest": job["hierarchy_digest"],
        "accepted": accepted,
        "status": "verified" if accepted else "needs_work",
        "review": assessment,
    }
    report = {**body, "report_digest": digest(body)}
    run.metadata["runtime_goal_verification"] = report
    job.update(
        state=report["status"], report_digest=report["report_digest"], finished_at=time.time()
    )
    run.add_event(
        "runtime.goal.verified",
        data={
            "job_id": job["job_id"],
            "report_digest": report["report_digest"],
            "status": report["status"],
            "attempt": job["attempts"],
        },
    )
    return previous, rows, report, job


def _seal(run, **kwargs):
    previous, rows, report, job = _review(run, **kwargs)
    outcomes = seal_local_outcomes(run, rows=rows, report=report, job=job)
    return previous, outcomes


@pytest.mark.parametrize("outcome,success", [("satisfied", True), ("unmet", False)])
def test_original_review_seals_once_in_original_running_job_cas(outcome, success):
    run = _run()
    decision = _revise(run)
    frozen = copy.deepcopy(decision)
    assert decision["local_contract"]["status"] == "available"
    assert decision["local_contract"]["goal_ids"] == [original_obligations(run)[0]["goal_id"]]
    _business_receipt(run)
    assert validated_local_outcome(run, decision)["success"] is None
    previous, outcomes = _seal(run, outcome=outcome)
    assert outcomes[0]["status"] == "verified", outcomes
    assert outcomes[0]["success"] is success
    assert outcomes[0]["independent"] is True
    assert decision == frozen
    preserve_replanning_evidence(run, previous, cas=True)
    unchanged = copy.deepcopy(run.to_dict())
    seal_local_outcomes(
        run,
        rows=list(run.metadata["xiaox_runtime"]["calls"].values()),
        report=run.metadata["runtime_goal_verification"],
        job=run.metadata["runtime_goal_verification_task"],
    )
    assert run.to_dict() == unchanged


@pytest.mark.parametrize(
    "case",
    [
        "root_and_child_only",
        "unknown_effect",
        "unsettled_cost",
        "other_revision",
        "outside_subtree",
        "no_gateway_source",
        "changed_model_call",
        "veto",
        "missing_goal",
        "independent_unmet_without_evidence",
        "unfinished_verifier_job",
        "different_verification_attempt",
    ],
)
def test_unprovable_local_outcomes_stay_unknown(case):
    run = _run()
    decision = _revise(run)
    row = _business_receipt(run)
    if case == "root_and_child_only":
        run.status = "completed"
        run.metadata["caller_outcome"] = {"verified": True, "independent": True, "success": True}
        assert validated_local_outcome(run, decision)["success"] is None
        return
    if case == "unknown_effect":
        row["state"] = "unknown"
    elif case == "unsettled_cost":
        row["reservation_state"] = "held"
        row["reservation_units"] = 1
    elif case == "other_revision":
        row["hierarchy_plan_version"] = 0
    elif case == "outside_subtree":
        row["goal_node_id"] = "other"
    _, rows, report, job = _review(
        run,
        veto=case == "veto",
        omit=case == "missing_goal",
        outcome="unmet" if case == "independent_unmet_without_evidence" else "satisfied",
    )
    if case == "no_gateway_source":
        run.metadata["xiaox_runtime"]["model_requests"].pop("fixture_verifier")
    elif case == "changed_model_call":
        run.llm_calls[-1].model = "different-model"
    elif case == "unfinished_verifier_job":
        job["state"] = "running"
    elif case == "different_verification_attempt":
        run.events[-1].data["attempt"] += 1
    elif case == "independent_unmet_without_evidence":
        # Even a correctly sourced independent negative without a new receipt is unknown.
        report["review"]["goals"][0]["evidence_ids"] = []
        report["report_digest"] = digest({k: v for k, v in report.items() if k != "report_digest"})
        job["report_digest"] = report["report_digest"]
        model = run.metadata["xiaox_runtime"]["model_requests"]["fixture_verifier"]
        model["verification_response"] = response(report["review"])
        model["verification_response_digest"] = digest(model["verification_response"])
        run.events[-1].data["report_digest"] = report["report_digest"]
    outcomes = seal_local_outcomes(run, rows=rows, report=report, job=job)
    assert outcomes[0]["status"] == "unknown", outcomes
    assert outcomes[0]["success"] is None
    assert not run.metadata.get(LOCAL_OUTCOMES_KEY)


def test_preexisting_receipt_is_never_new_revision_credit():
    run = _run()
    _revise(run)
    _business_receipt(run)
    second = _revise(run, another=True)
    assert second["local_contract"]["existing_call_ids"] == ["call-first"]
    _business_receipt(run, name="second", node="followup")
    _, outcomes = _seal(run)
    assert all(row["success"] is None for row in outcomes)
    assert not run.metadata.get(LOCAL_OUTCOMES_KEY)


def test_sealed_history_survives_later_revision_but_unsealed_history_does_not():
    run = _run()
    first = _revise(run)
    _business_receipt(run)
    _, outcomes = _seal(run)
    assert outcomes[0]["success"] is True
    original = copy.deepcopy(validated_local_outcome(run, first))
    second = _revise(run, another=True)
    assert second["local_contract"]["status"] == "unavailable"
    assert validated_local_outcome(run, first) == original

    pending = _run()
    old = _revise(pending)
    current = _revise(pending, another=True)
    _business_receipt(pending)
    _business_receipt(pending, name="second", node="followup")
    _, outcomes = _seal(pending)
    assert (
        next(row for row in outcomes if row["decision_id"] == old["decision_id"])["success"] is None
    )
    assert (
        next(row for row in outcomes if row["decision_id"] == current["decision_id"])["success"]
        is True
    )


@pytest.mark.parametrize("source", ["receipt", "model_response", "llm_usage", "verification_event"])
def test_revalidation_rejects_changed_original_sources(source):
    run = _run()
    decision = _revise(run)
    _business_receipt(run)
    _, outcomes = _seal(run)
    assert outcomes[0]["success"] is True
    if source == "receipt":
        run.metadata["xiaox_runtime"]["calls"]["call-first"]["receipt"]["success"] = False
    elif source == "model_response":
        model = run.metadata["xiaox_runtime"]["model_requests"]["fixture_verifier"]
        raw = response(review())
        model.update(verification_response=raw, verification_response_digest=digest(raw))
    elif source == "llm_usage":
        run.llm_calls[-1].cost_units += 1
    else:
        next(event for event in run.events if event.event_type == "runtime.goal.verified").data[
            "report_digest"
        ] = "0" * 64
    assert validated_local_outcome(run, decision)["success"] is None


def test_finished_job_cannot_self_authorize_observation_and_stale_save_cannot_erase_it():
    run = _run()
    _revise(run)
    _business_receipt(run)
    previous, rows, report, job = _review(run)
    already_finished = copy.deepcopy(run)
    seal_local_outcomes(run, rows=rows, report=report, job=job)
    assert run.metadata[LOCAL_OUTCOMES_KEY]
    with pytest.raises(ValueError, match="original verification CAS"):
        preserve_replanning_evidence(run, already_finished, cas=True)
    preserve_replanning_evidence(run, previous, cas=True)
    stale = copy.deepcopy(previous)
    preserve_replanning_evidence(stale, run, cas=False)
    assert stale.metadata[LOCAL_OUTCOMES_KEY] == run.metadata[LOCAL_OUTCOMES_KEY]
    forged = copy.deepcopy(run)
    forged.metadata[LOCAL_OUTCOMES_KEY].clear()
    with pytest.raises(ValueError, match="cannot change"):
        preserve_replanning_evidence(forged, run, cas=True)


def test_legacy_plan_and_legacy_decision_remain_executable_without_backfilled_contract():
    run = _run()
    decision = _revise(run, legacy=True)
    assert decision["local_contract"]["status"] == "unavailable"
    decision.pop("local_contract")
    decision["decision_sha256"] = digest(
        {key: value for key, value in decision.items() if key != "decision_sha256"}
    )
    frozen = copy.deepcopy(run)
    preserve_replanning_evidence(run, frozen, cas=True)
    assert run.metadata[DECISIONS_KEY] == frozen.metadata[DECISIONS_KEY]
    assert validated_local_outcome(run, decision)["status"] == "unknown"


@pytest.mark.parametrize("change", ["none", "missing_goal", "changed_source"])
def test_non_request_original_source_requires_exact_complete_inventory_mapping(change):
    obligations = [
        {"goal_id": "request_goal", "source": "查询first"},
        {"goal_id": "objective_goal", "source": "核对经营目标"},
    ]
    requirements = [
        {"requirement_id": row["goal_id"], "source": row["source"]} for row in obligations
    ]
    if change == "missing_goal":
        requirements.pop(0)
    elif change == "changed_source":
        requirements[-1]["source"] = "改写经营目标"
    proposal = {
        "expected_version": 0,
        "reason": "Reference the frozen original inventory",
        "requirements": requirements,
        "nodes": [
            {
                "node_id": "business",
                "goal": "核对原义务",
                "kind": "atomic",
                "covers": [row["requirement_id"] for row in requirements],
                "blocked_on": "Original capability unavailable",
            }
        ],
    }
    if change == "none":
        plan = revise_hierarchy(
            None, proposal, original_goal="查询first", calls={}, original_obligations=obligations
        )
        assert plan["requirements"] == requirements
    else:
        with pytest.raises(HierarchyError) as exc:
            revise_hierarchy(
                None,
                proposal,
                original_goal="查询first",
                calls={},
                original_obligations=obligations,
            )
        assert exc.value.code == "hierarchy_requirement_invalid"


def test_later_verifier_response_does_not_replace_the_sealed_source():
    run = _run()
    decision = _revise(run)
    _business_receipt(run)
    _, outcomes = _seal(run)
    assert outcomes[0]["success"] is True
    original = copy.deepcopy(validated_local_outcome(run, decision))
    observed = run.metadata[LOCAL_OUTCOMES_KEY][decision["decision_id"]]
    pinned_id = observed["model_source"]["request_id"]
    requests = run.metadata["xiaox_runtime"]["model_requests"]
    later_id = "fixture_later_verifier"
    requests[later_id] = {**copy.deepcopy(requests[pinned_id]), "usage_key": "later-usage"}
    later_call = copy.deepcopy(next(call for call in run.llm_calls if call.call_id == pinned_id))
    later_call.call_id = later_id
    later_call.metadata["usage_key"] = "later-usage"
    run.llm_calls.append(later_call)
    run.add_event(
        "runtime.model.completed", data={"request_id": later_id, "purpose": "verification"}
    )
    assert validated_local_outcome(run, decision) == original
    assert observed["model_source"]["request_id"] == pinned_id
    requests.pop(pinned_id)
    assert validated_local_outcome(run, decision)["success"] is None
