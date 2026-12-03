"""Candidate MCP -> real SQL -> original dispatcher, without a second runtime."""

from __future__ import annotations

import copy
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.plan_revision import goal_digest
from app.application.agent_orchestrator.run_models import AgentRun, active_plan_steps
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.domain.task_lifecycle.agent_runtime_results import receipt_verified
from app.domain.task_lifecycle.results import execution_result_proven_not_executed
from app.infrastructure.tenant_scope import tenant_scope
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_plan_revisions import _failed_native_child
from tests.test_application.test_xiaox_tools import _bind_goal, _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


@pytest.fixture
def review_transport(monkeypatch):
    """Only semantic response transport is controlled; schemas/source checks run."""
    calls = []

    def respond(bridge, binding, child, identity, name, payload, schema):
        calls.append(copy.deepcopy(payload))
        if payload["task"] == "freeze_original_plan_obligations":
            assert "candidate_graphs" not in payload
            assert "candidate_set" not in payload
            obligations = []
            coverage = []
            for index, (source_id, source) in enumerate(payload["source_catalogue"].items()):
                obligations.append(
                    {
                        "obligation_id": f"obligation-{index}",
                        "source_id": source_id,
                        "source": source["text"][:4000],
                        "kind": source["allowed_kinds"][0],
                        "applicability": "remaining_child"
                        if source_id.startswith("child:")
                        else "outside_child",
                        "reason": "Original source scope before candidate inspection",
                    }
                )
                coverage.append(
                    {"source_id": source_id, "status": "enumerated", "reason": "Preserved source"}
                )
            value = {"obligations": obligations, "source_coverage": coverage, "unknowns": []}
        else:
            assert payload["task"] == "review_frozen_candidate_graphs"
            value = {"candidates": [], "semantic_duplicates": []}
            for candidate_id, graph in payload["candidate_graphs"].items():
                assert "predictions" not in graph
                value["candidates"].append(
                    {
                        "candidate_id": candidate_id,
                        "quality": 0.95,
                        "confidence": 0.9,
                        "violations": [],
                        "coverage": [
                            {
                                "obligation_id": obligation["obligation_id"],
                                "status": "not_applicable"
                                if obligation["applicability"] == "outside_child"
                                else "covered",
                                "node_ids": []
                                if obligation["applicability"] == "outside_child"
                                else [node["node_id"] for node in graph["nodes"]],
                                "reason": "Graph implements this local contract; parent still requires its verifier",
                            }
                            for obligation in payload["frozen_inventory"]["obligations"]
                        ],
                    }
                )
        return schema.model_validate(value).model_dump(mode="json")

    monkeypatch.setattr("app.application.agent_runtime.plan_candidate_review._request", respond)
    return calls


def _candidate(identity, revision, schemas):
    return {
        "candidate_id": identity,
        "strategy": "direct" if len(revision["nodes"]) == 1 else "serial",
        "revision": copy.deepcopy(revision),
        "schema_digests": copy.deepcopy(schemas),
        "predictions": {
            name: {"value": 0.9, "confidence": 0.8, "rationale": "Explicitly model-estimated"}
            for name in ("success", "adaptability")
        },
        "provenance": {"generator": "controlled-semantic-fixture", "version": "1"},
    }


def _rpc(setup, name, arguments):
    return _invoke(setup.bridge, setup.grant.mcp_token, name, arguments)


def _evaluate(setup, arguments):
    return _rpc(setup, "evaluate_task_plans", arguments)


def _source_ledger(setup, run_id):
    return copy.deepcopy(setup.store.repository.get(run_id).metadata["strategy_candidates"])


def _evaluation_arguments(setup, call_id, candidates):
    context = _rpc(setup, "task_recovery_context", {"call_id": call_id})
    return {
        "call_id": call_id,
        "candidate_set": {
            "context_digest": context["selection"]["context_digest"],
            "candidates": copy.deepcopy(candidates),
        },
    }


def _register_candidates(setup, call_id, candidates):
    context = _rpc(setup, "task_recovery_context", {"call_id": call_id})
    registered = _rpc(
        setup,
        "propose_task_strategies",
        {
            "call_id": call_id,
            "batch": {
                "batch_id": "wg06-source",
                "context_digest": context["strategies"]["context_digest"],
                "candidates": [
                    {
                        "candidate_id": candidate["candidate_id"],
                        "approach": candidate["revision"]["reason"],
                        "revision": copy.deepcopy(candidate["revision"]),
                        "schema_digests": copy.deepcopy(candidate["schema_digests"]),
                        "success_probability": candidate["predictions"]["success"]["value"],
                    }
                    for candidate in candidates
                ],
            },
        },
    )
    assert registered["success"] is True
    assert [row["candidate_id"] for row in registered["candidates"]] == [
        candidate["candidate_id"] for candidate in candidates
    ]
    # Registering changes the original child ledger. Never reuse its prior
    # selection digest, even when the proposed execution graphs are identical.
    return _evaluation_arguments(setup, call_id, candidates)


def _query_candidates(setup, args, *, register=True):
    longer = args["revision"]
    shorter = copy.deepcopy(longer)
    shorter.update(
        reason="Use the currently available direct source",
        replacements={"action": ["direct"]},
        output_sources={"action": "direct"},
        nodes=[
            {
                **copy.deepcopy(longer["nodes"][1]),
                "node_id": "direct",
                "params": {"keyword": "direct"},
                "depends_on": [],
            }
        ],
        contracts={"direct": copy.deepcopy(longer["contracts"]["refine"])},
    )
    candidates = [
        _candidate("long", longer, args["schema_digests"]),
        _candidate("short", shorter, {"direct": args["schema_digests"]["refine"]}),
    ]
    prepare = _register_candidates if register else _evaluation_arguments
    return prepare(setup, args["call_id"], candidates)


def _assert_selected_source(run, decision_id, candidate_id):
    selected = run.metadata["plan_revision"]["history"][-1]["selected_strategy"]
    assert selected == {
        **run.metadata["plan_selection"]["origins"][candidate_id],
        "selection_reason": "WG06 host decision: " + decision_id,
        "attempt_id": "selected-attempt",
    }
    assert selected["candidate_id"] == candidate_id
    [event] = [event for event in run.events if event.event_type == "strategy.selected"]
    assert {key: event.data[key] for key in selected} == selected


def _submit(setup, result, *, call_id="original", **extra):
    return _rpc(
        setup,
        "revise_task_plan",
        {
            "call_id": call_id,
            "attempt_id": "selected-attempt",
            "selection_id": result["selection_id"],
            **extra,
        },
    )


def _execute_claim(setup, child_id, *, repository=None):
    repository = repository or SQLAlchemyAgentRunRepository(
        session_factory=setup.actor.factory, auto_create=False
    )
    queue = SQLAlchemyTaskExecutionRepository(session_factory=setup.actor.factory)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        orchestrator_factory=lambda repo: AgentOrchestrator(
            repository=repo, tool_executor=setup.bridge.orchestrator._tool_executor
        ),
    )
    claim = queue.claim("selection-worker", lease_seconds=30)
    assert claim is not None and claim.run_id == child_id
    dispatcher._execute_claim(claim, "selection-worker")
    return repository, repository.get(child_id)


def test_selected_candidate_reopens_same_sql_task_and_executes_once(
    bridge_setup, monkeypatch, review_transport
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    original = child.tool_calls[0].to_dict()
    proposal = _query_candidates(setup, args)
    source_ledger = _source_ledger(setup, child.run_id)
    result = _evaluate(setup, proposal)
    assert result["decision"]["selected_candidate_id"] == "short", result
    assert result["decision"]["solver"] == "ortools_cp_sat"
    assert result["decision"]["status"] == "OPTIMAL"
    assert dispatched == ["unavailable"] and notifications == []
    assert len(review_transport) == 2
    frozen = setup.store.repository.get(child.run_id)
    assert frozen.metadata["plan"] == child.metadata["plan"]
    assert frozen.metadata["plan_selection"]["review"]["full_parent_coverage"] is False
    replay = _evaluate(setup, proposal)
    assert replay["replayed"] and replay["selection_id"] == result["selection_id"]
    assert len(review_transport) == 2
    committed = _submit(setup, result)
    assert committed["revision_committed"] and committed["run_id"] == child.run_id
    assert notifications == [True]
    repository, completed = _execute_claim(setup, child.run_id)
    assert completed.status == "completed", completed.to_dict()
    assert [step.node_id for step in active_plan_steps(completed)] == ["direct"]
    assert (
        completed.metadata["task_context"]["task_id"] == child.metadata["task_context"]["task_id"]
    )
    assert completed.metadata["plan_selection"]["activated_version"] == 1
    assert completed.metadata["strategy_candidates"] == source_ledger
    _assert_selected_source(completed, result["selection_id"], "short")
    assert completed.tool_calls[0].to_dict() == original
    assert dispatched == ["unavailable", "direct"]
    assert _submit(setup, result)["replayed"] is True
    assert dispatched == ["unavailable", "direct"]
    assert repository.get(setup.run.run_id).status == "running"
    with pytest.raises(XiaoxBindingError) as stale:
        _evaluate(setup, proposal)
    assert stale.value.code == "selection_context_changed"
    assert repository.get(child.run_id).metadata["plan_revision"]["version"] == 1


def test_illegal_high_scoring_candidate_is_rejected_before_semantic_review(
    bridge_setup, monkeypatch, review_transport
):
    setup = bridge_setup
    child, args, dispatched, _ = _failed_native_child(setup, monkeypatch)
    proposal = _query_candidates(setup, args, register=False)
    attack = copy.deepcopy(proposal["candidate_set"]["candidates"][1])
    attack["candidate_id"] = "illegal-perfect"
    attack["revision"]["nodes"][0]["params"]["tenant_id"] = 999
    attack["predictions"] = {
        name: {"value": 1.0, "confidence": 1.0} for name in ("quality", "success", "adaptability")
    }
    proposal["candidate_set"]["candidates"].append(attack)
    proposal = _register_candidates(setup, args["call_id"], proposal["candidate_set"]["candidates"])
    registered = setup.store.repository.get(child.run_id).metadata["strategy_candidates"]
    [rejected] = [
        row
        for row in registered["batches"][0]["results"]
        if row["candidate_id"] == "illegal-perfect"
    ]
    assert rejected["status"] == "rejected" and rejected["error_code"] == "identity_override"
    result = _evaluate(setup, proposal)
    assert result["decision"]["selected_candidate_id"] == "short"
    assert "strategy_candidate_rejected" in result["decision"]["rejected"]["illegal-perfect"]
    assert "illegal-perfect" not in review_transport[-1]["candidate_graphs"]
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"]


def test_callers_cannot_replace_the_frozen_winner_or_choose_host_weights(
    bridge_setup, monkeypatch, review_transport
):
    setup = bridge_setup
    child, args, dispatched, _ = _failed_native_child(setup, monkeypatch)
    proposal = _query_candidates(setup, args)
    malicious = copy.deepcopy(proposal)
    malicious["candidate_set"]["weights"] = {"quality": 1.0}
    with pytest.raises(XiaoxBindingError) as error:
        _evaluate(setup, malicious)
    assert error.value.code == "selection_contract_invalid"
    result = _evaluate(setup, proposal)
    for override in (
        {"revision": args["revision"], "schema_digests": args["schema_digests"]},
        {"strategy_candidate_id": "long"},
        {"strategy_candidate_id": "outside-original-batch"},
        {"selection_reason": "The model declares this candidate approved"},
    ):
        with pytest.raises(XiaoxBindingError) as error:
            _submit(setup, result, **override)
        assert error.value.code == "selection_winner_mismatch"
    assert not (setup.store.repository.get(child.run_id).metadata.get("plan_revision") or {}).get(
        "history"
    )
    assert dispatched == ["unavailable"]


def test_unregistered_candidates_never_reach_semantic_review_or_execution(
    bridge_setup, monkeypatch, review_transport
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    result = _evaluate(
        setup,
        _query_candidates(setup, args, register=False),
    )
    assert result["decision"]["status"] == "INFEASIBLE"
    assert result["decision"]["selected_candidate_id"] is None
    for identity in ("long", "short"):
        assert "strategy_candidate_missing" in result["decision"]["rejected"][identity]
    assert review_transport == []
    saved = setup.store.repository.get(child.run_id)
    assert "strategy_candidates" not in saved.metadata
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert saved.tool_calls[0].to_dict() == child.tool_calls[0].to_dict()
    with pytest.raises(XiaoxBindingError) as error:
        _submit(setup, result)
    assert error.value.code == "selection_not_feasible"
    assert dispatched == ["unavailable"] and notifications == []


@pytest.mark.parametrize("changed_field", ["revision", "schema"])
def test_registered_candidate_content_cannot_be_swapped_for_evaluation(
    bridge_setup, monkeypatch, review_transport, changed_field
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    proposal = _query_candidates(setup, args)
    before = _source_ledger(setup, child.run_id)
    alternative = copy.deepcopy(proposal["candidate_set"]["candidates"][1])
    if changed_field == "revision":
        alternative["revision"]["nodes"][0]["params"]["keyword"] = "different-business-request"
    else:
        alternative["schema_digests"]["direct"] = "0" * 64
    proposal["candidate_set"]["candidates"] = [alternative]
    result = _evaluate(setup, proposal)
    assert result["decision"]["status"] == "INFEASIBLE"
    assert result["decision"]["selected_candidate_id"] is None
    assert "strategy_selection_mismatch" in result["decision"]["rejected"]["short"]
    assert review_transport == []
    saved = setup.store.repository.get(child.run_id)
    assert saved.metadata["strategy_candidates"] == before
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert saved.tool_calls[0].to_dict() == child.tool_calls[0].to_dict()
    assert not any(event.event_type == "strategy.selected" for event in saved.events)
    with pytest.raises(XiaoxBindingError) as error:
        _submit(setup, result)
    assert error.value.code == "selection_not_feasible"
    assert dispatched == ["unavailable"] and notifications == []


@pytest.mark.parametrize(
    "change",
    [
        "authority",
        "schema",
        "deadline",
        "budget",
        "child_progress",
        "parent_receipt",
        "goal_answer",
    ],
)
def test_changed_context_cannot_activate_an_old_winner(
    bridge_setup, monkeypatch, review_transport, change
):
    from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2
    from app.infrastructure.xiaox import plan_revisions, plan_selection

    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    if change == "budget":
        parent = setup.store.repository.get(setup.run.run_id)
        parent.metadata["ai_cost_budget_units"] = 10000
        setup.store.repository.save(parent)
    if change == "deadline":
        setup.store.update(
            setup.run.run_id,
            lambda run, metadata: metadata.update(execution_deadline_at=time.time() + 600),
        )
    result = _evaluate(setup, _query_candidates(setup, args))
    assert result["decision"]["selected_candidate_id"] == "short", result
    expected_dispatches = ["unavailable"]
    if change == "authority":
        setup.store.close(setup.run.run_id, reason="cancelled")
    elif change == "schema":
        specs = build_tool_specs_v2()
        monkeypatch.setitem(
            specs,
            ("customers", "query"),
            replace(specs[("customers", "query")], version="changed-after-selection"),
        )
    elif change == "deadline":
        deadline = setup.store.get(setup.run.run_id).metadata["execution_deadline_at"]
        monkeypatch.setattr(plan_selection, "time", SimpleNamespace(time=lambda: deadline + 1))
    elif change == "budget":
        parent = setup.store.repository.get(setup.run.run_id)
        parent.metadata["ai_cost_units_total"] = 10001
        setup.store.repository.save(parent)
    elif change in {"parent_receipt", "goal_answer"}:
        original_preflight = plan_revisions.preflight_revision
        changed_after_preflight = []

        def preflight_then_change_parent(*arguments, **keywords):
            admitted = original_preflight(*arguments, **keywords)
            assert keywords.get("selection_id") == result["selection_id"]
            assert not changed_after_preflight
            if change == "parent_receipt":
                completed = _rpc(
                    setup,
                    "execute_action",
                    {
                        "call_id": "new-parent-evidence",
                        "tool_id": "customers",
                        "action": "query",
                        "params": {"keyword": "new-parent-evidence"},
                    },
                )
                assert completed["status"] == "completed", completed
                assert setup.store.repository.get(completed["run_id"]).status == "completed"
                expected_dispatches.append("new-parent-evidence")
            else:
                parent = setup.store.repository.get(setup.run.run_id)
                parent.add_event(
                    "runtime.input_answered",
                    "用户已补充原始任务约束",
                    {
                        "question": "只需要哪一类客户？",
                        "answer": "仅核查成都客户",
                        "input_data": None,
                    },
                )
                setup.store.repository.save(parent)
            changed_after_preflight.append(True)
            return admitted

        # Run the real admission first; mutate the parent only after the initial
        # winner check, so rejection must come from the publication fence.
        monkeypatch.setattr(plan_revisions, "preflight_revision", preflight_then_change_parent)
    else:
        current = setup.store.repository.get(child.run_id)
        current.metadata["external_resource_revision"] = "changed"
        setup.store.repository.save(current)
    with pytest.raises(XiaoxBindingError) as error:
        _submit(setup, result)
    expected = {
        "schema": {"strategy_context_stale"},
        "deadline": {"selection_budget_changed"},
        "budget": {"selection_budget_invalid"},
        "child_progress": {"selection_context_changed"},
        "parent_receipt": {"selection_context_changed"},
        "goal_answer": {"selection_context_changed"},
    }
    if change in expected:
        assert error.value.code in expected[change]
    if change in {"parent_receipt", "goal_answer"}:
        assert changed_after_preflight == [True]
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == expected_dispatches and notifications == []


def test_evaluation_rounds_are_bounded_on_original_sql(bridge_setup, monkeypatch, review_transport):
    setup = bridge_setup
    child, args, dispatched, _ = _failed_native_child(setup, monkeypatch)
    proposal = _query_candidates(setup, args)
    source_ledger = _source_ledger(setup, child.run_id)
    for index in range(4):
        proposal["candidate_set"]["candidates"][0]["predictions"]["success"]["value"] = (
            0.5 + index / 10
        )
        _evaluate(setup, proposal)
    assert setup.store.repository.get(child.run_id).metadata["plan_selection"]["round"] == 4
    before = len(review_transport)
    proposal["candidate_set"]["candidates"][0]["predictions"]["success"]["value"] = 0.95
    with pytest.raises(XiaoxBindingError) as error:
        _evaluate(setup, proposal)
    assert error.value.code == "selection_limit_reached"
    assert len(review_transport) == before
    assert setup.store.repository.get(child.run_id).metadata["strategy_candidates"] == source_ledger
    assert dispatched == ["unavailable"]


def test_changed_host_policy_re_evaluates_registered_set_and_activates_original_task(
    bridge_setup, monkeypatch, tmp_path, review_transport
):
    from app.domain.neuro.cognition.plan_constraints import (
        SoftConstraints,
        load_soft_constraints,
        save_soft_constraints,
    )
    from app.domain.task_lifecycle.plan_selection import SelectionPolicy

    policy_path = tmp_path / "soft_constraints.json"
    monkeypatch.setenv("XCAGI_SOFT_CONSTRAINTS_PATH", str(policy_path))
    configured = SelectionPolicy(minimum_confidence=0.5)
    assert (
        save_soft_constraints(SoftConstraints(plan_selection=configured.model_dump(mode="json")))
        == policy_path
    )
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    proposal = _query_candidates(setup, args)
    original_source = _source_ledger(setup, child.run_id)
    first = _evaluate(setup, proposal)
    old_record = copy.deepcopy(setup.store.repository.get(child.run_id).metadata["plan_selection"])
    assert first["decision"]["selected_candidate_id"] == "short", first

    changed = load_soft_constraints()
    changed_weights = {**configured.weights, "quality": 0.20, "risk": 0.20}
    changed.plan_selection["weights"] = changed_weights
    assert save_soft_constraints(changed) == policy_path
    assert load_soft_constraints().plan_selection["weights"] == changed_weights
    with pytest.raises(XiaoxBindingError) as obsolete:
        _submit(setup, first)
    assert obsolete.value.code == "selection_policy_changed"
    assert notifications == [] and dispatched == ["unavailable"]

    # The registered graph DTOs and caller payload remain byte-for-byte the
    # same; changing the original host policy must still open a new evaluation.
    second = _evaluate(setup, proposal)
    current = setup.store.repository.get(child.run_id)
    new_record = current.metadata["plan_selection"]
    assert second["selection_id"] != first["selection_id"]
    assert new_record["round"] == old_record["round"] + 1
    assert new_record["candidate_set_digest"] == old_record["candidate_set_digest"]
    assert new_record["policy_version"] != old_record["policy_version"]
    assert new_record["policy"]["weights"] == changed_weights
    assert current.metadata["strategy_candidates"] == original_source
    assert current.metadata["plan"] == child.metadata["plan"]
    assert second["decision"]["selected_candidate_id"] == "short", second
    committed = _submit(setup, second)
    assert committed["revision_committed"] is True and committed["run_id"] == child.run_id
    assert notifications == [True]
    _, completed = _execute_claim(setup, child.run_id)
    assert completed.status == "completed", completed.to_dict()
    assert completed.tool_calls[0].to_dict() == child.tool_calls[0].to_dict()
    assert completed.metadata["strategy_candidates"] == original_source
    _assert_selected_source(completed, second["selection_id"], "short")
    assert dispatched == ["unavailable", "direct"]


def test_missing_independent_review_is_unknown_and_never_switches(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    result = _evaluate(setup, _query_candidates(setup, args))
    assert result["decision"]["status"] == "UNKNOWN"
    assert result["decision"]["selected_candidate_id"] is None
    assert (
        setup.store.repository.get(child.run_id).metadata["plan_selection"]["review"]["error_code"]
        == "plan_review_config_missing"
    )
    with pytest.raises(XiaoxBindingError) as error:
        _submit(setup, result)
    assert error.value.code == "selection_not_feasible"
    assert dispatched == ["unavailable"] and notifications == []


def test_unknown_original_business_effect_prevents_candidate_admission(
    bridge_setup, monkeypatch, review_transport
):
    setup = bridge_setup
    dispatched, notifications = [], []
    spec = _rpc(setup, "capability_describe", {"tool_id": "customers", "action": "query"})[
        "capability"
    ]

    def uncertain(tool, action, params):
        dispatched.append(params["keyword"])
        return {"success": False, "error_code": "external_ack_lost", "outcome_unknown": True}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", uncertain
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
        lambda: SimpleNamespace(notify=lambda: notifications.append(True)),
    )
    receipt = _rpc(
        setup,
        "execute_action",
        {
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "unavailable"},
            "call_id": "original",
        },
    )
    assert receipt["status"] == "unknown"
    child = setup.store.repository.get(receipt["run_id"])
    with pytest.raises(XiaoxBindingError) as recovery_error:
        _rpc(setup, "task_recovery_context", {"call_id": "original"})
    assert recovery_error.value.code == "reconciliation_required"
    contract = child.metadata["plan"]["metadata"]["node_contracts"]["action"]
    args = {
        "call_id": "original",
        "schema_digests": dict.fromkeys(("lookup", "refine"), spec["schema_digest"]),
        "revision": {
            "base_version": 0,
            "goal_digest": goal_digest(child),
            "reason": "Alternative must not replay an unknown effect",
            "replacements": {"action": ["lookup", "refine"]},
            "output_sources": {"action": "refine"},
            "nodes": [
                {
                    "node_id": name,
                    "tool_id": "customers",
                    "action": "query",
                    "params": {"keyword": name},
                    "risk": spec["risk"],
                    "idempotent": spec["idempotent"],
                    "depends_on": ["lookup"] if name == "refine" else [],
                }
                for name in ("lookup", "refine")
            ],
            "contracts": {name: copy.deepcopy(contract) for name in ("lookup", "refine")},
        },
    }
    # No new selection context can be issued while the original effect is
    # unknown. The binding must reject before looking at any caller context.
    with pytest.raises(XiaoxBindingError) as selection_error:
        _evaluate(
            setup,
            {
                "call_id": "original",
                "candidate_set": {
                    "context_digest": goal_digest(child),
                    "candidates": [
                        _candidate("alternative", args["revision"], args["schema_digests"])
                    ],
                },
            },
        )
    assert selection_error.value.code == "reconciliation_required"
    assert review_transport == []
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_selected_customer_plan_requires_new_approval_and_writes_one_real_row(
    trusted_actor, monkeypatch, tmp_path, review_transport
):
    from app.application.agent_orchestrator import tool_executor
    from app.db.models import PurchaseUnit

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
    actor = trusted_actor(permissions=["customer.edit", "customer.view"])
    published = []

    def record_neuro_event(topic, payload, source):
        published.append((topic, copy.deepcopy(payload), source))
        return True

    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_runtime.publish_neuro_event_runtime", record_neuro_event
    )
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    parent = AgentRun(
        str(actor.user_id), "创建候选选优验收客户，联系人张三，确保仅一条记录", status="running"
    )
    parent.metadata["runtime_context"] = {**actor.context, "execution_autonomy_level": 3}
    _bind_goal(parent)
    repository.save(parent)
    store, params = XiaoxBindingStore(repository), {"unit_name": "候选选优验收客户"}
    grant = store.create(parent.run_id)

    bridge = XiaoxToolBridge(
        store,
        AgentOrchestrator(
            repository=repository,
            tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
        ),
    )
    setup = SimpleNamespace(actor=actor, store=store, run=parent, grant=grant, bridge=bridge)

    def approve(identity):
        child = repository.get(identity)
        token = issue_approval_grant(child, principal_id=str(actor.user_id))["grant"]
        approve_and_enqueue(
            repository,
            queue,
            run_id=identity,
            token=token,
            principal_id=str(actor.user_id),
            runtime_context=actor.context,
            authenticated_actor_binding=actor.context["_actor_authorization"],
        )
        return _execute_claim(setup, identity, repository=repository)[1]

    def row_count():
        with tenant_scope(actor.tenant_id), actor.factory() as db:
            return (
                db.query(PurchaseUnit)
                .filter_by(tenant_id=actor.tenant_id, unit_name=params["unit_name"])
                .count()
            )

    original_guard = tool_executor._validate_local_mutation_input

    def reject_first(tool, action, arguments):
        if (tool, action) == ("customers", "create"):
            return {
                "success": False,
                "error_code": "tool_unavailable",
                "message": "controlled admission failure",
            }
        return original_guard(tool, action, arguments)

    set_agent_run_repository_for_tests(repository)
    try:
        receipt = _rpc(
            setup,
            "execute_action",
            {
                "tool_id": "customers",
                "action": "create",
                "params": params,
                "call_id": "original-create",
            },
        )
        assert receipt["pending_approval"] is True
        with monkeypatch.context() as injection:
            injection.setattr(tool_executor, "_validate_local_mutation_input", reject_first)
            failed = approve(receipt["run_id"])
        assert execution_result_proven_not_executed(failed.steps[0].output)
        original = failed.tool_calls[0].to_dict()
        context = _rpc(setup, "task_recovery_context", {"call_id": "original-create"})
        specs = {
            action: _rpc(setup, "capability_describe", {"tool_id": "customers", "action": action})[
                "capability"
            ]
            for action in ("query", "create")
        }
        old_id = failed.steps[0].node_id
        contract = failed.metadata["plan"]["metadata"]["node_contracts"][old_id]
        candidates = []
        for identity, actions in (
            ("short", (("create", "create"),)),
            ("long", (("inspect", "query"), ("recheck", "query"), ("create", "create"))),
        ):
            nodes = [
                {
                    "node_id": name,
                    "tool_id": "customers",
                    "action": action,
                    "params": (
                        {"keyword": params["unit_name"]}
                        if action == "query"
                        else {**params, "contact_person": "张三"}
                    ),
                    "risk": specs[action]["risk"],
                    "idempotent": specs[action]["idempotent"],
                    "depends_on": [actions[index - 1][0]] if index else [],
                }
                for index, (name, action) in enumerate(actions)
            ]
            revision = {
                "base_version": 0,
                "goal_digest": context["recovery"]["goal_digest"],
                "reason": "Request fresh approval for the original customer creation",
                "replacements": {old_id: [node["node_id"] for node in nodes]},
                "output_sources": {old_id: "create"},
                "nodes": nodes,
                "contracts": {
                    node["node_id"]: {
                        **copy.deepcopy(contract),
                        "output_schema": specs[node["action"]]["output_schema"],
                    }
                    for node in nodes
                },
            }
            candidates.append(
                _candidate(
                    identity,
                    revision,
                    {node["node_id"]: specs[node["action"]]["schema_digest"] for node in nodes},
                )
            )
        monkeypatch.setattr(
            "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
            lambda: SimpleNamespace(notify=lambda: None),
        )
        evaluated = _evaluate(
            setup,
            _register_candidates(setup, "original-create", candidates),
        )
        evaluations = repository.get(failed.run_id).metadata["plan_selection"]["evaluations"]
        reasons = {row["candidate_id"]: row["rejection_reasons"] for row in evaluations}
        strategy = _source_ledger(setup, failed.run_id)
        preview = {
            record["candidate_id"]: record["error_code"]
            for batch in strategy["batches"]
            for record in batch["results"]
        }
        assert evaluated["decision"]["status"] == "OPTIMAL", (reasons, preview)
        assert evaluated["decision"]["selected_candidate_id"] == "short", evaluated
        frozen = repository.get(failed.run_id).metadata["plan_selection"]
        source_ledger = _source_ledger(setup, failed.run_id)
        [selected] = [
            candidate
            for candidate in frozen["candidate_set"]["candidates"]
            if candidate["candidate_id"] == evaluated["decision"]["selected_candidate_id"]
        ]
        selected_nodes = selected["revision"]["nodes"]
        committed = _submit(setup, evaluated, call_id="original-create")
        assert committed["run_id"] == failed.run_id
        assert (
            _execute_claim(setup, failed.run_id, repository=repository)[1].status == "waiting_user"
        )
        assert row_count() == 0
        completed = approve(failed.run_id)
        assert completed.status == "completed", completed.to_dict()
        [row] = store.receipt_snapshot(parent.run_id)
        assert receipt_verified(row)
        assert completed.tool_calls[0].to_dict() == original
        assert completed.metadata["strategy_candidates"] == source_ledger
        _assert_selected_source(completed, evaluated["selection_id"], "short")
        assert [step.node_id for step in active_plan_steps(completed)] == [
            node["node_id"] for node in selected_nodes
        ]
        assert len(completed.tool_calls) == 1 + len(selected_nodes)
        [proposal] = [
            payload["proposal"]
            for topic, payload, _ in published
            if topic == "evolution.reflect"
            and (payload.get("proposal") or {}).get("kind") == "candidate_plan_selection"
        ]
        assert proposal["stage"] == "proposed"
        assert proposal["acceptance"] == "BLOCKED"
        assert proposal["automatically_applied"] is False
        assert proposal["source"]["success"] is True
        assert proposal["source"]["selected_candidate_id"] == selected["candidate_id"]
        assert proposal["source"]["original_goal_completion"] == "unknown"
        assert proposal["source"]["verified_call_ids"] == [completed.tool_calls[-1].call_id]
        assert sorted(proposal["source"]["contract_verified_read_call_ids"]) == sorted(
            call.call_id for call in completed.tool_calls[1:] if call.action == "query"
        )
        assert completed.metadata["selection_learning"]["candidate_id"] == proposal["candidate_id"]
        assert completed.metadata["selection_learning"]["queued"] is True
        assert _submit(setup, evaluated, call_id="original-create")["replayed"] is True
        assert row_count() == 1
        assert repository.get(parent.run_id).status == "running"
    finally:
        set_agent_run_repository_for_tests(None)
