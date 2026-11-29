"""Decision contract canaries and read-only diagnosis, not real model acceptance."""

from __future__ import annotations

import copy
import json
import time

import pytest

from app.application.agent_orchestrator.action_decision_health import action_decision_evidence
from app.application.agent_orchestrator.run_diagnostics import diagnose_run, scan_agent_diagnostics
from app.application.agent_orchestrator.run_models import AgentRun
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from tests.fixtures.xiaox_goal_review import bind_declared_intent, goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.test_application.test_agent_run_diagnostics import _persist
from tests.test_application.test_agent_run_diagnostics import ledger as ledger


def _completed_runtime():
    run = AgentRun("private-owner", "private action request", status="completed")
    run.metadata["runtime_type"] = "xiaox"
    run.metadata["xiaox_runtime"] = {}
    run.metadata["runtime_goal_contract"] = build_goal_contract(run)
    run.metadata["runtime_goal_verification"] = {
        "status": "needs_work",
        "accepted": False,
        "feedback": "private unmet objective",
    }
    run.final_output = {"xiaox_result": {"ok": True, "output": "private false success"}}
    return run


def test_completed_runtime_with_explicit_unverified_goal_is_diagnosed():
    run = _completed_runtime()
    before = run.to_dict()
    assert diagnose_run(run, now=time.time()) == {
        "layer": "decision",
        "kind": "completion_unverified",
        "code": "completion_unverified",
    }
    assert run.to_dict() == before


@pytest.mark.parametrize(
    "code", ["business_action_required", "action_no_progress", "action_budget_exhausted"]
)
def test_decision_failure_retains_exact_structured_cause(code):
    run = AgentRun("u", "m", status="blocked")
    run.metadata.update(runtime_failure_stage="goal_verification", runtime_failure_kind=code)
    run.final_output = {"xiaox_result": {"ok": False, "execution_state": "blocked"}}
    assert diagnose_run(run, now=time.time()) == {"layer": "decision", "kind": code, "code": code}


@pytest.mark.parametrize("code", ["action_no_progress", "action_budget_exhausted"])
def test_runtime_stop_reason_survives_original_goal_failure_and_diagnostic_replay(code):
    from app.application.agent_orchestrator.run_diagnostic_evidence import (
        build_reproduction,
        replay_reproduction,
    )

    run = AgentRun("u", "m", status="blocked")
    run.final_output = {
        "xiaox_result": {
            "ok": False,
            "execution_state": "blocked",
            "exit_status": "goal_verification_required",
            "decision_stop_reason": code,
        }
    }
    before = run.to_dict()
    expected = {"layer": "decision", "kind": code, "code": code}
    assert diagnose_run(run, now=time.time()) == expected
    assert replay_reproduction(build_reproduction(run, now=time.time())) == expected
    assert run.to_dict() == before
    run.final_output["xiaox_result"].update(exit_status="unknown", execution_state="unknown")
    assert diagnose_run(run, now=time.time())["code"] == "business_outcome_unknown"


def test_legacy_completion_without_review_is_unknown_not_a_proven_regression():
    run = _completed_runtime()
    run.metadata.pop("runtime_goal_verification")
    assert diagnose_run(run, now=time.time()) is None


@pytest.mark.parametrize("status", ["completed", "succeeded"])
@pytest.mark.parametrize("missing", ["runtime_goal_contract", "runtime_goal_verification"])
def test_completed_frozen_task_missing_required_evidence_is_diagnosed(status, missing):
    from app.application.agent_orchestrator.run_diagnostic_evidence import (
        build_reproduction,
        replay_reproduction,
    )

    run = _completed_runtime()
    run.status = status
    bind_declared_intent(run, goal(run.message, kind="write"))
    run.metadata.pop(missing)
    before = run.to_dict()
    code = "goal_changed" if missing == "runtime_goal_contract" else "completion_unverified"
    expected = {"layer": "decision", "kind": code, "code": code}
    assert diagnose_run(run, now=time.time()) == expected
    assert replay_reproduction(build_reproduction(run, now=time.time())) == expected
    assert run.to_dict() == before


def test_frozen_task_waiting_for_input_without_result_review_remains_unmeasured():
    run = _completed_runtime()
    run.status = "waiting_user"
    bind_declared_intent(run, goal(run.message, kind="write"))
    run.metadata.pop("runtime_goal_verification")
    assert action_decision_evidence(run) is None
    assert diagnose_run(run, now=time.time()) is None


def test_verified_original_reply_is_not_flagged_but_changed_goal_is(verifier):
    verifier.run.message = "解释库存"
    verifier.run.metadata["runtime_goal_contract"] = build_goal_contract(verifier.run)
    verifier.output, verifier.rows = "库存是当前持有的货物数量。", []
    verifier.replies = [
        response(review(goal(verifier.run.message, kind="reply", evidence_ids=["response"])))
    ]
    report = verifier.verify()
    assert report["accepted"] is True
    state, result = verifier.classify(report)
    assert state == "completed"
    run = verifier.run
    run.status, run.final_output = state, {"xiaox_result": result}
    run.metadata["runtime_goal_verification"] = copy.deepcopy(report)
    assert diagnose_run(run, now=time.time()) is None
    run.message = "different private objective"
    assert diagnose_run(run, now=time.time()) == {
        "layer": "decision",
        "kind": "goal_changed",
        "code": "goal_changed",
    }


def test_report_cannot_replace_missing_authoritative_action_obligations(verifier):
    verifier.run.message = "解释库存"
    verifier.run.metadata["runtime_goal_contract"] = build_goal_contract(verifier.run)
    verifier.output, verifier.rows = "库存是当前持有的货物数量。", []
    declared = goal(verifier.run.message, kind="reply", evidence_ids=["response"])
    bind_declared_intent(verifier.run, declared)
    verifier.replies = [response(review(declared))]
    report = verifier.verify()
    assert report["accepted"] is True
    assert report["action_obligations"] == verifier.run.metadata["runtime_action_obligations"]
    run = verifier.run
    run.status = "completed"
    run.final_output = {"xiaox_result": {"ok": True, "output": verifier.output}}
    run.metadata["runtime_goal_verification"] = report
    assert diagnose_run(run, now=time.time()) is None
    run.metadata.pop("runtime_action_obligations")
    assert diagnose_run(run, now=time.time()) == {
        "layer": "decision",
        "kind": "completion_unverified",
        "code": "completion_unverified",
    }


@pytest.mark.parametrize("missing", [None, "runtime_goal_verification", "runtime_goal_contract"])
def test_sql_completed_regression_opens_one_original_work_order_without_replay(ledger, missing):
    from app.application.agent_orchestrator.run_diagnostic_evidence import replay_reproduction
    from app.db.models.agent import AgentRunRecord

    repository, queue, factory, observed, ssot = ledger
    run = _persist(repository, factory)
    run.metadata["runtime_type"] = "xiaox"
    run.metadata["runtime_goal_contract"] = build_goal_contract(run)
    bind_declared_intent(run, goal(run.message, kind="write"))
    run.metadata["runtime_goal_verification"] = {"status": "needs_work", "accepted": False}
    if missing:
        run.metadata.pop(missing)
    run.status, run.final_output = (
        "completed",
        {"xiaox_result": {"ok": True, "output": "private success claim"}},
    )
    # Inject a contradictory historical SQL row, bypassing normal write guards.
    with factory.begin() as db:
        record = db.get(AgentRunRecord, run.run_id)
        record.status = "completed"
        record.payload_json = json.dumps(run.to_dict())
    before = repository.get(run.run_id).to_dict()
    assert scan_agent_diagnostics(repository=repository, cursor={}) == 1
    assert scan_agent_diagnostics(repository=repository, cursor={}) == 1
    orders = ssot.list_work_orders()
    assert len(orders) == len(observed["faults"]) == 1
    assert queue.get(run.run_id) is None
    assert repository.get(run.run_id).to_dict() == before
    evidence = orders[0]["history"][0]["context"]["diagnostic"]
    assert evidence["business_replay_allowed"] is False
    code = "goal_changed" if missing == "runtime_goal_contract" else "completion_unverified"
    assert replay_reproduction(evidence["reproduction"]) == {
        "layer": "decision",
        "kind": code,
        "code": code,
    }
    assert "private success claim" not in json.dumps(evidence)
    assert "private business prompt" not in json.dumps(evidence)


@pytest.mark.parametrize("mutation", ["private_field", "non_boolean"])
def test_decision_diagnostic_replay_rejects_extra_or_coerced_facts(mutation):
    from app.application.agent_orchestrator.run_diagnostic_evidence import (
        build_reproduction,
        diagnostic_digest,
        replay_reproduction,
    )

    snapshot = build_reproduction(_completed_runtime(), now=time.time())
    facts = snapshot["inputs"]["run"]["decision_evidence"]
    if mutation == "private_field":
        facts["goal"] = "private objective"
    else:
        facts["goal_intact"] = "true"
    snapshot["sha256"] = diagnostic_digest(
        {key: value for key, value in snapshot.items() if key != "sha256"}
    )
    with pytest.raises(ValueError):
        replay_reproduction(snapshot)


def test_default_dispatcher_start_runs_contract_canaries_and_exposes_their_scope(monkeypatch):
    from app.application.agent_orchestrator import task_dispatcher as dispatcher_module
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    dispatcher = dispatcher_module.AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    monkeypatch.setattr(dispatcher, "_run_loop", lambda: None)
    dispatcher.start()
    dispatcher.stop()
    result = dispatcher.snapshot()["action_decision"]
    assert result["status"] == "passed"
    assert result["evidence_mode"] == "local_contract_canary"
    assert result["real_model_quality"] == "not_measured"
    assert len(result["checks"]) >= 5 and all(result["checks"].values())


def test_broken_installed_stop_contract_blocks_dispatcher_before_worker_creation(monkeypatch):
    from app.application.agent_orchestrator import action_decision_health as health
    from app.application.agent_orchestrator import task_dispatcher as dispatcher_module
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    dispatcher = dispatcher_module.AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    monkeypatch.setattr(health, "classify_runtime_result", lambda *_args: "completed")
    threads = []
    monkeypatch.setattr(
        dispatcher_module.threading, "Thread", lambda **kwargs: threads.append(kwargs)
    )
    with pytest.raises(RuntimeError, match="action_decision_contract_check_failed"):
        dispatcher.start()
    assert threads == []
    assert dispatcher.snapshot()["running"] is False
