"""Adversarial checks over the original revision CAS and compensation receipts."""

from __future__ import annotations

import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.plan_revision import (
    PlanRevisionError,
    prepare_plan_revision,
    remaining_dependency_recovery,
)
from app.application.agent_orchestrator.result_verification import summarize_verification
from app.application.agent_orchestrator.resume_transaction import retry_and_enqueue
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository
from app.application.workflow.workflow_types import Branch, plan_from_dict
from tests.application.test_dependency_compensation import dispatch_original, queue_compensation
from tests.application.test_dependency_compensation import original_task as original_task
from tests.application.test_dependency_replanning import (
    admit_replacement,
    dispatch_remaining,
    replacement_plan,
    settle_then_revise,
)
from tests.application.test_dependency_replanning import remaining_task as remaining_task


def _settle(case):
    queue_compensation(case)
    result = dispatch_original(case, automatic=True)
    assert result.metadata["dependency_compensation"]["state"] == "settled"
    return result


def test_a_valid_recovery_proof_cannot_enter_a_new_run_without_original_cas(
    remaining_task, tmp_path
):
    case = remaining_task
    _settle(case)
    admitted = admit_replacement(case)
    assert remaining_dependency_recovery(admitted) is not None
    engine = create_engine(f"sqlite:///{tmp_path / 'forged-initial-history.db'}")
    repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        with pytest.raises(ValueError, match="首次保存"):
            repository.save(copy.deepcopy(admitted))
        assert repository.get(admitted.run_id) is None
    finally:
        engine.dispose()


@pytest.mark.parametrize("mutation", ["insert", "replace", "delete", "append"])
def test_normal_saves_cannot_add_or_rewrite_a_recovery_proof(remaining_task, mutation):
    case = remaining_task
    old = _settle(case)
    admitted = admit_replacement(case)
    proof = admitted.metadata["plan_revisions"][-1]["remaining_recovery"]
    if mutation == "insert":
        forged = copy.deepcopy(old)
        forged.metadata["plan_revisions"][-1]["remaining_recovery"] = copy.deepcopy(proof)
    else:
        forged = copy.deepcopy(admitted)
        if mutation == "replace":
            altered = forged.metadata["plan_revisions"][-1]["remaining_recovery"]
            altered["goal_contracts"] = {}
            altered["historical_node_ids"] = [step.node_id for step in forged.steps]
            altered["recovery_id"] = canonical_hash(
                {key: value for key, value in altered.items() if key != "recovery_id"}
            )
        elif mutation == "delete":
            forged.metadata["plan_revisions"][-1].pop("remaining_recovery")
        else:
            forged.metadata["plan_revisions"].append(
                copy.deepcopy(forged.metadata["plan_revisions"][-1])
            )
    before = copy.deepcopy(case.repository.get(admitted.run_id).to_dict())
    with pytest.raises(ValueError):
        case.repository.save(forged)
    assert case.repository.get(admitted.run_id).to_dict() == before


@pytest.mark.parametrize("mutation", ["delete", "params", "condition", "schema", "binding"])
def test_replanning_cannot_delete_or_weaken_original_remaining_goal(remaining_task, mutation):
    case = remaining_task
    _settle(case)
    proposal = replacement_plan(case)
    goal = next(node for node in proposal.nodes if node.node_id == "goal")
    if mutation == "delete":
        proposal.nodes.remove(goal)
    elif mutation == "params":
        goal.params["keyword"] = "a different business objective"
    elif mutation == "condition":
        goal.condition = {"kind": "status", "source": "replacement_source", "is": "failed"}
    elif mutation == "schema":
        goal.input_bindings["limit"]["schema"] = {}
    else:
        goal.input_bindings.pop("limit")
    before = copy.deepcopy(case.repository.get(case.run.run_id).to_dict())
    with pytest.raises(PlanRevisionError):
        admit_replacement(case, proposal)
    assert case.repository.get(case.run.run_id).to_dict() == before


def test_declaring_compensation_done_without_an_original_undo_receipt_is_not_recovery(
    remaining_task,
):
    case = remaining_task
    forged = copy.deepcopy(case.run)
    source = next(step for step in forged.steps if step.node_id == "derived")
    forged.metadata["compensated_node_ids"] = [source.node_id]
    forged.metadata["compensation_results"] = [
        {"step_id": source.step_id, "success": True, "outcome": "completed"}
    ]
    with pytest.raises(PlanRevisionError, match="补偿"):
        prepare_plan_revision(
            forged,
            replacement_plan(case),
            expected_revision=forged.metadata["plan"]["revision"],
            actor_id="owner",
            reason="a caller claimed the undo completed",
            runtime_context=forged.metadata["runtime_context"],
            registry=case.registry,
        )
    with case.engine.connect() as db:
        assert db.exec_driver_sql("SELECT id FROM derived_effect ORDER BY id").scalars().all() == [
            10,
            11,
        ]
    assert case.calls == []


def test_unknown_original_undo_cannot_be_hidden_by_a_replacement_graph(remaining_task):
    case = remaining_task
    queue_compensation(case)
    unknown = dispatch_original(case, automatic=True, unknown=True)
    assert case.queue.get(unknown.run_id).state == "unknown"
    before = copy.deepcopy(unknown.to_dict())
    assert case.queue.lifecycle(unknown.run_id)["effects"]
    with pytest.raises(PlanRevisionError):
        admit_replacement(case)
    assert case.repository.get(unknown.run_id).to_dict() == before
    assert case.queue.lifecycle(unknown.run_id)["effects"]
    assert case.queue.claim("must-not-replay", run_id=unknown.run_id, lease_seconds=30) is None
    assert case.calls == [("products", "delete", {"id": 10})]


def test_a_later_revision_fences_the_old_claimed_workers_run_snapshot(remaining_task):
    case = remaining_task
    settle_then_revise(case)
    old_claim = case.queue.claim("old-revision-worker", lease_seconds=30)
    assert old_claim is not None
    stale = case.repository.get(case.run.run_id)
    original_revision = stale.metadata["plan"]["revision"]
    proposal = plan_from_dict(stale.metadata["plan"])
    next(node for node in proposal.nodes if node.node_id == "replacement_source").params[
        "keyword"
    ] = "updated trusted replacement query"
    revised = admit_replacement(case, proposal)
    assert revised.metadata["plan"]["revision"] == original_revision + 1
    claimed = ClaimedRunRepository(case.repository, old_claim, "old-revision-worker")
    stale.status = "running"
    next(step for step in stale.steps if step.node_id == "replacement_source").status = "running"
    before = copy.deepcopy(case.repository.get(revised.run_id).to_dict())
    with pytest.raises(ValueError):
        claimed.save(stale)
    assert case.repository.get(revised.run_id).to_dict() == before
    assert case.calls == [("products", "delete", {"id": 10})]


def test_compensation_auxiliary_steps_and_receipts_survive_graph_replacement(remaining_task):
    case = remaining_task
    settled = _settle(case)
    undo = next(step for step in settled.steps if step.node_id.startswith("compensation_"))
    raw = {call.call_id: copy.deepcopy(call.to_dict()) for call in settled.tool_calls}
    revised = admit_replacement(case)
    assert (
        next(step for step in revised.steps if step.step_id == undo.step_id).to_dict()
        == undo.to_dict()
    )
    assert {call.call_id: call.to_dict() for call in revised.tool_calls} == raw
    missing = copy.deepcopy(revised)
    missing.steps = [step for step in missing.steps if step.step_id != undo.step_id]
    try:
        case.repository.save(missing)
    except ValueError:
        pass
    retained = case.repository.get(revised.run_id)
    assert (
        next(step for step in retained.steps if step.step_id == undo.step_id).to_dict()
        == undo.to_dict()
    )
    assert {call.call_id: call.to_dict() for call in retained.tool_calls} == raw


def test_skipping_the_required_goal_never_satisfies_the_replanned_business_obligation(
    remaining_task,
):
    case = remaining_task
    _settle(case)
    proposal = replacement_plan(case)
    router = next(node for node in proposal.nodes if node.node_id == "replacement_source")
    router.branches = [Branch("goal", {"key": "version", "equals": -1})]
    router.next = "replacement_effect"
    revised = admit_replacement(case, proposal)
    retry_and_enqueue(
        case.repository, run_id=revised.run_id, principal_id="owner", runtime_context={}
    )
    result = dispatch_remaining(case)
    assert next(step for step in result.steps if step.node_id == "goal").status == "skipped"
    assert not any(params.get("keyword") == "goal" for _, _, params in case.calls)
    assert result.status != "completed"
    assert case.queue.get(result.run_id).state != "succeeded"
    report = summarize_verification(result)
    assert report["accepted"] is False
    assert report["remaining_recovery"]["required_goal_node_ids"] == ["goal"]
    assert report["remaining_recovery"]["verified_goal_node_ids"] == []
