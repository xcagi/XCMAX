"""Original MCP -> SQL CAS -> original dispatcher -> LangGraph revision contracts."""

from __future__ import annotations

import copy
import time
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import active_plan_steps
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.test_application.test_xiaox_tools import (
    _invoke,
    bind_official_customers,
    official_customers_output,
)
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _failed_native_child(setup, monkeypatch):
    dispatched = []

    def dispatch(tool, action, params):
        keyword = params.get("keyword", "")
        dispatched.append(keyword)
        if keyword == "unavailable":
            return {
                "success": False,
                "error_code": "business_rule",
                "message": "source unavailable",
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        return official_customers_output(setup.actor, keyword)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    notifications = []
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
        lambda: SimpleNamespace(notify=lambda: notifications.append(True)),
    )
    result = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "unavailable"},
            "call_id": "original",
        },
    )
    assert result["status"] == "failed", result
    context = setup.bridge.invoke(
        setup.grant.mcp_token, "task_recovery_context", {"call_id": "original"}
    )
    spec = setup.bridge.invoke(
        setup.grant.mcp_token,
        "capability_describe",
        {
            "tool_id": "customers",
            "action": "query",
        },
    )["capability"]
    child = setup.store.repository.get(result["run_id"])
    contract = child.metadata["plan"]["metadata"]["node_contracts"]["action"]
    revision = {
        "base_version": 0,
        "goal_digest": context["recovery"]["goal_digest"],
        "reason": "Use two independently verifiable available queries for the remaining goal",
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
    }
    return (
        child,
        {
            "call_id": "original",
            "attempt_id": "alternative-1",
            "revision": revision,
            "schema_digests": dict.fromkeys(("lookup", "refine"), spec["schema_digest"]),
        },
        dispatched,
        notifications,
    )


def test_native_failure_is_replaced_under_original_run_and_reopened_sql(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    original_call = child.tool_calls[0].to_dict()
    result = setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert result["revision_committed"] is True and result["verified"] is False
    assert result["run_id"] == child.run_id
    assert result["receipt"]["status"] == "queued"
    assert dispatched == ["unavailable"] and notifications == [True]
    fresh = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
    restored = fresh.get(child.run_id)
    assert restored.metadata["runtime_context"]["parent_run_id"] == setup.run.run_id
    assert restored.tool_calls[0].to_dict() == original_call
    assert [step.node_id for step in active_plan_steps(restored)] == ["lookup", "refine"]
    assert restored.metadata["plan_revision"]["version"] == 1
    # Execute via the original public dispatch boundary after storage reopen.
    continued = AgentOrchestrator(
        repository=fresh, tool_executor=setup.bridge.orchestrator._tool_executor
    ).execute_dispatched_run(child.run_id)
    assert continued.status == "completed", continued.to_dict()
    assert dispatched == ["unavailable", "lookup", "refine"]
    bridge = XiaoxToolBridge(XiaoxBindingStore(fresh), AgentOrchestrator(repository=fresh))
    receipt = bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert receipt["success"] is receipt["verified"] is True
    assert receipt["plan_revision"]["version"] == 1
    assert len(receipt["tool_calls"]) == 3
    assert fresh.get(child.run_id).tool_calls[0].to_dict() == original_call
    # Lost submission ACK returns the same revision; there is no third query.
    replay = bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert replay["replayed"] is True and replay["plan_version"] == 1
    assert dispatched == ["unavailable", "lookup", "refine"]
    # Child verification never completes the original parent's business goal.
    assert fresh.get(setup.run.run_id).status == "running"


def test_revised_success_is_usable_by_original_goal_verifier(bridge_setup, monkeypatch):
    from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

    setup = bridge_setup
    child, args, _dispatched, _notifications = _failed_native_child(setup, monkeypatch)
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    [row] = setup.store.receipt_snapshot(setup.run.run_id)
    assert row["receipt"]["verified"] is True
    assert receipt_verified(row), "superseded failure must not poison the active verified graph"
    assert len(setup.store.repository.get(child.run_id).tool_calls) == 3


def test_recursive_replacement_reuses_settled_prefix_and_original_parent(bridge_setup, monkeypatch):
    from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

    setup = bridge_setup
    child, args, dispatched, _notifications = _failed_native_child(setup, monkeypatch)

    def dispatch(tool, action, params):
        keyword = params["keyword"]
        dispatched.append(keyword)
        if keyword == "refine":
            return {
                "success": False,
                "error_code": "business_rule",
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        return official_customers_output(setup.actor, keyword)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    first = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    assert first.status == "failed"
    frozen = next(call.to_dict() for call in first.tool_calls if call.node_id == "lookup")
    context = setup.bridge.invoke(
        setup.grant.mcp_token, "task_recovery_context", {"call_id": "original"}
    )
    assert context["recovery"]["base_version"] == 1
    # Official independent customers readback settles the retained prefix.
    # This does not claim a business write effect on the parent goal.
    assert frozen["metadata"]["verification"]["status"] == "verified"
    assert frozen["metadata"]["verification"]["accepted"] is True
    assert frozen["metadata"]["verification"]["code"] == "result_verified"
    assert context["recovery"]["verified_results"]
    assert all(row.get("node_id") == "lookup" for row in context["recovery"]["verified_results"])
    next_args = copy.deepcopy(args)
    next_args["attempt_id"] = "alternative-2"
    proposal = next_args["revision"]
    proposal.update(
        base_version=1, replacements={"refine": ["finish"]}, output_sources={"refine": "finish"}
    )
    proposal["nodes"] = [
        {**proposal["nodes"][1], "node_id": "finish", "params": {"keyword": "finish"}}
    ]
    proposal["contracts"] = {"finish": proposal["contracts"]["refine"]}
    next_args["schema_digests"] = {"finish": args["schema_digests"]["refine"]}
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", next_args)
    fresh = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
    resumed = AgentOrchestrator(
        repository=fresh, tool_executor=setup.bridge.orchestrator._tool_executor
    ).execute_dispatched_run(child.run_id)
    assert resumed.status == "completed", resumed.error
    assert dispatched == ["unavailable", "lookup", "refine", "finish"]
    assert next(call.to_dict() for call in resumed.tool_calls if call.node_id == "lookup") == frozen
    assert resumed.metadata["plan_revision"]["version"] == 2
    assert len(resumed.metadata["plan_revision"]["attempts"]) == 2
    [row] = setup.store.receipt_snapshot(setup.run.run_id)
    assert receipt_verified(row)
    assert fresh.get(setup.run.run_id).status == "running"


@pytest.mark.parametrize("goal_status", ["satisfied", "unmet"])
def test_original_goal_review_still_decides_after_revised_graph_completes(
    bridge_setup, monkeypatch, request, goal_status
):
    setup = bridge_setup
    original_deadline = time.time() + 60
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata.update(
            deadline_at=original_deadline, execution_deadline_at=original_deadline
        ),
    )
    child, args, _dispatched, _notifications = _failed_native_child(setup, monkeypatch)
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    rows = setup.store.receipt_snapshot(setup.run.run_id)
    assert rows[0]["receipt"]["verified"] is True
    original = setup.store.repository.get(setup.run.run_id)
    assert original.status == "running"
    assert original.metadata["xiaox_runtime"]["deadline_at"] == original_deadline
    # Only the model transport is controlled. The independent goal verifier and
    # its deterministic source/receipt checks consume the real reopened ledger.
    independent = request.getfixturevalue("verifier")
    independent.run.__dict__.update(copy.deepcopy(original.__dict__))
    independent.rows = rows
    independent.output = "已按原目标读取替代来源，等待独立目标验收。"
    official_goals = original.metadata["runtime_goal_contract"]["obligations"]["goals"]
    independent.replies = [
        response(
            review(
                *(
                    goal(
                        item["source"],
                        goal_id=item["goal_id"],
                        source_id=item["source_id"],
                        kind=item["kind"],
                        status=goal_status,
                        evidence_ids=[child.run_id] if goal_status == "satisfied" else [],
                    )
                    for item in official_goals
                )
            )
        )
    ]
    report = independent.verify()
    assert report["accepted"] is (goal_status == "satisfied"), {
        key: report.get(key) for key in ("status", "error_code", "feedback", "errors")
    }
    status, classified = independent.classify(report)
    assert (status == "completed") is (goal_status == "satisfied")
    assert classified["business_completed"] is (goal_status == "satisfied")


@pytest.mark.parametrize(
    "tamper,code",
    [
        ("schema", "schema_changed"),
        ("goal", "goal_changed"),
        ("authority", "identity_override"),
        ("output", "incompatible_output"),
    ],
)
def test_rejected_alternatives_do_not_execute_or_reset_attempts(
    bridge_setup, monkeypatch, tamper, code
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    if tamper == "schema":
        args["schema_digests"]["lookup"] = "0" * 64
    elif tamper == "goal":
        args["revision"]["goal_digest"] = "0" * 64
    elif tamper == "authority":
        args["revision"]["nodes"][0]["params"]["tenant_id"] = 999
    else:
        args["revision"]["contracts"]["refine"]["output_schema"] = {"type": "string"}
    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert error.value.code == code
    saved = setup.store.repository.get(child.run_id)
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert saved.metadata["plan_revision"]["version"] == 0
    assert len(saved.metadata["plan_revision"]["attempts"]) == 1
    assert dispatched == ["unavailable"] and notifications == []


@pytest.mark.parametrize("attempt_id", [1, True, ["alternative"], {"attempt": "alternative"}])
def test_revision_attempt_identity_cannot_be_coerced_into_a_new_request(
    bridge_setup, monkeypatch, attempt_id
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    args["attempt_id"] = attempt_id
    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert error.value.code == "revision_attempt_invalid"
    saved = setup.store.repository.get(child.run_id)
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert saved.metadata.get("plan_revision") == child.metadata.get("plan_revision")
    assert dispatched == ["unavailable"] and notifications == []


def test_revoked_parent_cannot_publish_an_alternative(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    setup.store.close(setup.run.run_id, reason="cancelled")
    with pytest.raises(XiaoxBindingError):
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert setup.store.repository.get(child.run_id).metadata.get("plan_revision") is None
    assert dispatched == ["unavailable"] and notifications == []


def _time_budget_bridge(
    trusted_actor, monkeypatch, tmp_path, *, ledger_factory=None, runtime_config=None
):
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_runtime.verification_budget import initialize_verification_budget
    from tests.test_application.test_xiaox_binding import make_binding

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "time-budget-usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    actor = trusted_actor(permissions=["customer.edit", "customer.view", "business_db.read"])
    bind_official_customers(actor, monkeypatch, ("lookup", "refine", "finish", "later", "overlap"))
    ledger_actor = SimpleNamespace(
        user_id=actor.user_id,
        context=actor.context,
        factory=ledger_factory if ledger_factory is not None else actor.factory,
    )
    # Authorization remains backed by trusted_actor's real host sessions. Only
    # the original task ledger and queue use the independently selected database.
    store, run, grant = make_binding(
        ledger_actor,
        runtime_config={"max_active_seconds": 40.0} if runtime_config is None else runtime_config,
    )
    store.update(
        run.run_id,
        lambda parent, metadata: initialize_verification_budget(
            parent, metadata, context_window=32000, max_model_calls=24, total_seconds=40.0
        ),
    )
    orchestrator = AgentOrchestrator(
        repository=store.repository,
        tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
    )
    return SimpleNamespace(
        actor=actor, store=store, run=run, grant=grant, bridge=XiaoxToolBridge(store, orchestrator)
    )


def _controlled_runtime_clock(monkeypatch):
    from datetime import UTC, datetime

    clock = [float(int(time.time()))]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def iso():
        return datetime.fromtimestamp(clock[0], UTC).isoformat()

    monkeypatch.setattr("app.application.agent_orchestrator.run_models.utc_now_iso", iso)
    monkeypatch.setattr("app.application.agent_orchestrator.run_sql_repository.utc_now_iso", iso)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_execution_sql_repository.utc_now_iso", iso
    )
    return clock


def test_original_time_budget_survives_revisions_restart_and_new_child(
    trusted_actor, monkeypatch, tmp_path
):
    from datetime import datetime

    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_runtime.verification_budget import (
        record_runtime_time,
        runtime_time_remaining,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path)
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: record_runtime_time(metadata, clock[0] - 2.0, clock[0]),
    )
    child, args, dispatched, _notifications = _failed_native_child(setup, monkeypatch)
    original_call = child.tool_calls[0].to_dict()
    original_limit = setup.store.get(setup.run.run_id).metadata["runtime_config"]
    queue = SQLAlchemyTaskExecutionRepository(session_factory=setup.actor.factory)

    def dispatch(tool, action, params):
        keyword = params["keyword"]
        dispatched.append(keyword)
        clock[0] += {"lookup": 5.0, "refine": 7.0, "finish": 4.0, "later": 6.0}[keyword]
        if keyword == "refine":
            return {
                "success": False,
                "error_code": "business_rule",
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        return official_customers_output(setup.actor, keyword)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )

    def execute_claim(repository):
        claim = queue.claim("time-worker", lease_seconds=120.0, run_id=child.run_id)
        assert claim is not None
        AgentTaskDispatcher(
            execution_repository=queue,
            run_repository=repository,
            orchestrator_factory=lambda repo: AgentOrchestrator(
                repository=repo, tool_executor=setup.bridge.orchestrator._tool_executor
            ),
        )._execute_claim(claim, "time-worker")
        return repository.get(child.run_id)

    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    first = execute_claim(setup.store.repository)
    assert first.status == "failed", first.to_dict()
    prefix = next(call.to_dict() for call in first.tool_calls if call.node_id == "lookup")
    used = setup.store.reconcile_active_time(setup.run.run_id)
    assert used.metadata["active_seconds"] == 14.0
    assert used.metadata["active_reserved_seconds"] == 0.0
    assert runtime_time_remaining(used.run, used.metadata) == 16.0

    next_args = copy.deepcopy(args)
    next_args["attempt_id"] = "time-alternative-2"
    revision = next_args["revision"]
    revision.update(
        base_version=1, replacements={"refine": ["finish"]}, output_sources={"refine": "finish"}
    )
    revision["nodes"] = [
        {**revision["nodes"][1], "node_id": "finish", "params": {"keyword": "finish"}}
    ]
    revision["contracts"] = {"finish": revision["contracts"]["refine"]}
    next_args["schema_digests"] = {"finish": args["schema_digests"]["refine"]}
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", next_args)
    queued = queue.get(child.run_id)
    assert queued is not None
    assert datetime.fromisoformat(queued.available_at).timestamp() == clock[0]
    reopened = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
    resumed = execute_claim(reopened)
    assert resumed.status == "completed", resumed.to_dict()
    assert resumed.tool_calls[0].to_dict() == original_call
    assert next(call.to_dict() for call in resumed.tool_calls if call.node_id == "lookup") == prefix
    assert resumed.metadata["plan_revision"]["version"] == 2
    assert len(resumed.metadata["plan_revision"]["attempts"]) == 2
    store = XiaoxBindingStore(reopened)
    bridge = XiaoxToolBridge(
        store,
        AgentOrchestrator(
            repository=reopened, tool_executor=setup.bridge.orchestrator._tool_executor
        ),
    )
    receipt = bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert receipt["verified"] is True
    assert store.get(setup.run.run_id).metadata["active_seconds"] == 18.0
    first_cost = reopened.get(child.run_id).metadata.get("ai_cost_units_total", 0)

    later_args = {
        "tool_id": "customers",
        "action": "query",
        "params": {"keyword": "later"},
        "call_id": "later-original-child",
    }
    later = _invoke(bridge, setup.grant.mcp_token, "execute_action", later_args)
    assert later["verified"] is True and later["run_id"] != child.run_id
    settled = store.reconcile_active_time(setup.run.run_id)
    assert settled.metadata["runtime_config"] == original_limit
    assert settled.metadata["active_seconds"] == 24.0
    assert settled.metadata["active_reserved_seconds"] == 0.0
    assert settled.metadata["verification_budget"]["seconds"] == 10.0
    assert runtime_time_remaining(settled.run, settled.metadata) == 6.0
    assert runtime_time_remaining(settled.run, settled.metadata, verification=True) == 16.0
    assert reopened.get(child.run_id).metadata.get("ai_cost_units_total", 0) == first_cost
    assert settled.run.metadata.get("ai_cost_units_total", 0) == first_cost + reopened.get(
        later["run_id"]
    ).metadata.get("ai_cost_units_total", 0)
    repeated = _invoke(bridge, setup.grant.mcp_token, "execute_action", later_args)
    assert repeated["run_id"] == later["run_id"]
    assert store.get(setup.run.run_id).metadata["active_seconds"] == 24.0
    assert dispatched == ["unavailable", "lookup", "refine", "finish", "later"]

    start = clock[0]
    clock[0] += 6.0
    store.update(
        setup.run.run_id, lambda _run, metadata: record_runtime_time(metadata, start, clock[0])
    )
    with pytest.raises(XiaoxBindingError) as error:
        _invoke(
            bridge,
            setup.grant.mcp_token,
            "execute_action",
            {**later_args, "call_id": "over-budget", "params": {"keyword": "never"}},
        )
    assert error.value.code == "runtime_budget_exhausted"
    final = store.get(setup.run.run_id)
    assert final.metadata["active_seconds"] == 30.0
    assert runtime_time_remaining(final.run, final.metadata, verification=True) == 10.0
    assert "over-budget" not in final.metadata["calls"]
    assert dispatched == ["unavailable", "lookup", "refine", "finish", "later"]
    assert final.run.status == "running"


def test_parent_child_overlap_is_one_active_interval(trusted_actor, monkeypatch, tmp_path):
    from app.application.agent_runtime.verification_budget import (
        record_runtime_time,
        runtime_time_remaining,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path)
    started = clock[0]
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata.update(
            active_started_at=started,
            deadline_at=started + 40.0,
            execution_deadline_at=started + 30.0,
        ),
    )
    clock[0] += 5.0
    dispatched = []

    def dispatch(tool, action, params):
        dispatched.append(params["keyword"])
        clock[0] += 5.0
        return official_customers_output(setup.actor, params["keyword"])

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    receipt = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "overlap"},
            "call_id": "one",
        },
    )
    assert receipt["verified"] is True
    current = setup.store.get(setup.run.run_id)
    assert runtime_time_remaining(current.run, current.metadata) == 20.0

    def finish(_run, metadata):
        record_runtime_time(metadata, metadata.pop("active_started_at"), clock[0])

    final = setup.store.update(setup.run.run_id, finish)
    assert final.metadata["active_seconds"] == 10.0
    assert final.metadata["active_budget"]["measured"] == [[started, started + 10.0]]
    assert final.metadata["active_reserved_seconds"] == 0.0
    assert dispatched == ["overlap"]


def test_unstarted_approval_wait_does_not_consume_original_active_time(
    trusted_actor, monkeypatch, tmp_path
):
    from app.application.agent_runtime.verification_budget import runtime_time_remaining

    clock = _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path)
    waiting = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "waiting for original approval"},
            "call_id": "approval",
        },
    )
    assert waiting["pending_approval"] is True and waiting["verified"] is False
    child = setup.store.repository.get(waiting["run_id"])
    assert child.status == "waiting_user" and child.tool_calls == []
    assert not ((child.metadata.get("execution") or {}).get("active_time") or {}).get("segments")
    clock[0] += 600.0
    reopened = XiaoxBindingStore(
        SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
    )
    binding = reopened.check_current(
        setup.run.run_id, generation=setup.grant.binding.metadata["generation"]
    )
    assert binding.metadata["active_seconds"] == 0.0
    assert binding.metadata["active_reserved_seconds"] == 0.0
    assert binding.metadata["active_budget"]["unconfirmed"] == {}
    assert runtime_time_remaining(binding.run, binding.metadata) == 30.0
    assert reopened.repository.get(child.run_id).tool_calls == []
