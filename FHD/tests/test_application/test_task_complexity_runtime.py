"""Original SQL run/MCP recognition contracts, without paid model calls."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_events import RunEvent
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime.task_complexity import (
    CONFIG_KEY,
    EVENT,
    KEY,
    complexity_view,
    initialize_complexity,
    observation_identity,
    observe_complexity,
    recognition_instructions,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.domain.task_lifecycle.task_complexity import DIMENSIONS
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import (
    freeze_inventory,
    official_inventory_requirements,
    response,
    review,
)
from tests.fixtures.xiaox_goal_review import goal as fixture_goal
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.fixtures.xiaox_runtime import Store, Transport, completed
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


def _report(message="执行企业任务", *, tools=()):
    return {
        "intent": "execution",
        "explicit_goals": [
            {"goal_id": "g1", "source_id": "request", "source_excerpt": message, "text": message}
        ],
        "implicit_prerequisites": [],
        "constraints": [],
        "conflicts": [],
        "dimensions": {
            name: {"score": 0, "confidence": 0.9, "evidence": [message]} for name in DIMENSIONS
        },
        "required_tools": list(tools),
        "dependency_edges": [],
        "collaboration": {"needed": False, "benefit": 0.0, "cost": 0.0, "reason": "无需委派"},
        "persistent_goal": {"requested": False, "evidence": []},
        "confidence": 0.9,
    }


@pytest.fixture
def setup_factory(trusted_actor, monkeypatch, tmp_path):
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

    monkeypatch.delenv("FHD_TASK_COMPLEXITY_ENABLED", raising=False)
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "complexity-usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    actor = trusted_actor(permissions=["customer.edit", "customer.view", "business_db.read"])

    def create(
        *,
        plan=None,
        attachments=None,
        metadata=None,
        context=None,
        initialize_recognition=True,
        create_binding=True,
        inventory_kind=None,
    ):
        repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
        run = AgentRun(user_id=str(actor.user_id), message="执行企业任务", status="running")
        run.metadata.update(runtime_type="xiaox", runtime_context=copy.deepcopy(actor.context))
        run.metadata["runtime_context"].update(copy.deepcopy(context or {}))
        run.metadata.update(copy.deepcopy(metadata or {}))
        goal = build_goal_contract(run, attachments=attachments)
        run.metadata.update(runtime_goal_contract=goal, runtime_goal_digest=goal["digest"])
        if plan is not None:
            run.metadata["plan"] = plan_to_dict(plan)
        if initialize_recognition:
            initialize_complexity(run)
        if inventory_kind:
            freeze_inventory(run, official_inventory_requirements(run, kind=inventory_kind))
        repository.save(run)
        store = XiaoxBindingStore(repository)
        grant = (
            store.create(
                run.run_id,
                allowed_actions=["customers.create", "customers.query"],
                runtime_config={"max_model_calls": 12, "max_cost_units": 25},
            )
            if create_binding
            else None
        )
        orchestrator = AgentOrchestrator(
            repository=repository,
            tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
        )
        return SimpleNamespace(
            actor=actor,
            run=run,
            repository=repository,
            store=store,
            grant=grant,
            bridge=XiaoxToolBridge(store, orchestrator),
        )

    return create


def _arguments(setup, report):
    current = complexity_view(setup.store.get(setup.run.run_id).run)
    return {
        "assessment": report,
        "expected_revision": current["revision"],
        "observation_digest": current["observation_digest"],
    }


def _assess(setup, report):
    return setup.bridge.invoke(setup.grant.mcp_token, "assess_task", _arguments(setup, report))


def _action(setup, action, *, call_id="call", params=None):
    description = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": action}
    )
    return setup.bridge.invoke(
        setup.grant.mcp_token,
        "execute_action",
        {
            "tool_id": "customers",
            "action": action,
            "call_id": call_id,
            "params": params or {},
            "schema_digest": description["capability"]["schema_digest"],
        },
    )


def _protected(run):
    runtime = run.metadata["xiaox_runtime"]
    return copy.deepcopy(
        {
            "run_id": run.run_id,
            "message": run.message,
            "user_id": run.user_id,
            "goal": run.metadata["runtime_goal_contract"],
            "context": run.metadata["runtime_context"],
            "thread_id": runtime.get("thread_id"),
            "calls": runtime.get("calls"),
            "model_requests": runtime.get("model_requests"),
            "model_usage": runtime.get("model_usage"),
            "runtime_config": runtime["runtime_config"],
            "allowed_actions": runtime["allowed_actions"],
            "reserved_cost_units": runtime.get("reserved_cost_units", 0),
            "active_seconds": runtime.get("active_seconds", 0),
        }
    )


def _assessment_events(run):
    return [event.to_dict() for event in run.events if event.event_type == EVENT]


def _record_unknown_write(setup):
    """Use the original SQL claim/receipt APIs for an unsettled business effect."""
    _assess(setup, _report(tools=["customers.create"]))
    description = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "create"}
    )
    binding = setup.store.get(setup.run.run_id)
    arguments = {
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "unsettled-original-effect"},
        "call_id": "original-write",
        "schema_digest": description["capability"]["schema_digest"],
    }
    claim, created = setup.store.claim_call(
        setup.run.run_id,
        **{key: value for key, value in arguments.items() if key != "schema_digest"},
        read_only=False,
        generation=binding.metadata["generation"],
    )
    assert created is True
    receipt = {
        "run_id": "",
        "task_id": claim["child_task_id"],
        "status": "unknown",
        "success": False,
        "verified": False,
        "reconciliation_required": True,
        "tool_calls": [],
    }
    setup.store.record_call(setup.run.run_id, arguments["call_id"], receipt=receipt)
    setup.store.update(setup.run.run_id, lambda run, _runtime: setattr(run, "status", "unknown"))
    return binding, receipt, arguments


def test_default_activation_and_mcp_discovery_use_existing_authority(setup_factory):
    setup = setup_factory()
    result = setup.bridge.invoke(setup.grant.mcp_token, "assess_task", {})
    assert result["success"] is True
    assert result["complexity"]["enabled"] is True
    assert result["complexity"]["level"] is None
    assert result["complexity"]["minimum_level"] == "C2"
    assert result["host_facts"]["available_tool_count"] == 2
    assert "available_tools" not in result["host_facts"]
    catalogue = setup.bridge.invoke(setup.grant.mcp_token, "capability_search", {})
    assert {f"{row['tool_id']}.{row['action']}" for row in catalogue["capabilities"]} == {
        "customers.create",
        "customers.query",
    }
    assert result["host_facts"]["can_delegate"] is False
    assert "assess_task" in recognition_instructions(setup.store.get(setup.run.run_id).run)
    assert any(
        tool.name == "assess_task"
        for tool in setup.bridge.list_tool_definitions(setup.grant.mcp_token)
    )
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.repository.list_recent()) == 1


@pytest.mark.parametrize(
    ("cost_limit", "used_reviews", "remaining"),
    [(100, 0, 60), (100, 2, 65), (35, 0, 0), (None, 0, None)],
)
def test_resource_advice_uses_original_sql_budget_and_review_reserve(
    setup_factory, cost_limit, used_reviews, remaining
):
    original = {
        "ai_cost_budget_units": cost_limit,
        "ai_cost_units_total": 17,
        "reserved_cost_units": 13,
    }
    setup = setup_factory(metadata=original)
    reserve = {"model_calls": 2, "max_model_calls": 3, "per_call_cost_units": 5}
    setup.store.update(
        setup.run.run_id,
        lambda _run, runtime: runtime.update(
            verification_budget=reserve,
            model_requests={
                f"review-{i}": {"purpose": "verification", "state": "completed"}
                for i in range(used_reviews)
            },
        ),
    )
    before = setup.repository.get(setup.run.run_id)
    report = _report()
    report["resources"] = {
        "cost_units": remaining + 1 if remaining is not None else 1,
        "confidence": 0.9,
        "evidence": ["剩余执行费用估算"],
    }
    result = _assess(setup, report)
    assert result["host_facts"]["remaining_cost_units"] == remaining
    assert result["host_facts"]["max_context_tokens"] is None
    assert result["host_facts"]["max_output_tokens"] is None
    assert result["host_facts"]["remaining_active_seconds"] is None
    advice = result["complexity"]
    assert advice["level"] == "C1"
    assert advice["resources"]["kind"] == "estimate"
    assert advice["resources"]["budget_status"] == ("unknown" if remaining is None else "exceeded")
    assert advice["strategy"] == ("single_tool" if remaining is None else "safe_pause")
    assert advice["risks"]["host_authorization"] == "required"
    saved = setup.repository.get(setup.run.run_id)
    assert {key: saved.metadata[key] for key in original} == original
    assert _protected(saved) == _protected(before)
    assert saved.metadata["xiaox_runtime"]["verification_budget"] == reserve


@pytest.mark.parametrize("compact_limit", [24000, None])
def test_real_sql_runtime_freezes_sdk_model_capacities_once(
    setup_factory, verifier, tmp_path, compact_limit
):
    from app.application.agent_runtime.xiaox_runtime import run_xiaox_agent
    from app.infrastructure.xiaox import XiaoxTransportConfig

    setup = setup_factory(
        initialize_recognition=False, create_binding=False, inventory_kind="reply"
    )
    config = XiaoxTransportConfig(
        runtime_root=tmp_path.resolve(),
        scope_id="sql-capacity-fixture",
        model=verifier.config.model,
        provider_url=verifier.config.provider_url,
        provider_token="synthetic-placeholder",
        mcp_url="http://127.0.0.1:41111/mcp",
        mcp_token="synthetic-placeholder",
        context_window=32000,
        auto_compact_token_limit=compact_limit,
        turn_timeout_seconds=30,
    )
    transport = Transport(SimpleNamespace(log=[], run=setup.run), completed("已收到任务。"))
    verifier.replies = [
        response(review(fixture_goal(setup.run.message, kind="reply", evidence_ids=["response"])))
    ]
    result = asyncio.run(
        run_xiaox_agent(
            run_id=setup.run.run_id,
            task=setup.run.message,
            system_prompt="Controlled SDK capacity fixture",
            config=config,
            binding_store=setup.store,
            transport_factory=transport.factory,
            completion_mode="reply",
            runtime_config={"provider_id": "synthetic", "route_identity": "synthetic-route"},
        )
    )
    assert result["ok"] is True, result
    saved = setup.repository.get(setup.run.run_id)
    expected = {"context_window": 32000}
    if compact_limit is not None:
        expected["max_output_tokens"] = 8000
    assert saved.metadata[CONFIG_KEY]["model_capacities"] == expected
    assert len(transport.inputs) == len(verifier.requests) == 1
    original = copy.deepcopy(saved.metadata)
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    resumed = reopened.update(
        setup.run.run_id,
        lambda run, _runtime: initialize_complexity(
            run, model_capacities={"context_window": 64000, "max_output_tokens": 16000}
        ),
    )
    assert resumed.run.metadata == original


@pytest.mark.parametrize(
    ("policy", "idempotent", "irreversible", "unknown"),
    [
        ({}, False, False, True),
        ({"reversible": True}, False, False, False),
        ({"reversible": False}, True, True, False),
        ({"reversible": "false"}, False, False, True),
    ],
)
def test_host_tool_reversibility_requires_explicit_boolean_policy(
    setup_factory, monkeypatch, policy, idempotent, irreversible, unknown
):
    setup = setup_factory()
    specs = list(setup.bridge.visible_actions(setup.store.get(setup.run.run_id), []))
    specs = [
        replace(spec, policy=policy, idempotent=idempotent) if spec.action == "create" else spec
        for spec in specs
    ]
    monkeypatch.setattr(setup.bridge, "visible_actions", lambda _binding, _words: iter(specs))
    result = _assess(setup, _report(tools=["customers.create"]))
    risks = result["complexity"]["risks"]
    assert result["complexity"]["level"] == "C1"
    assert risks["irrevocable_tools"] == (["customers.create"] if irreversible else [])
    assert risks["non_idempotent_tools"] == ([] if idempotent else ["customers.create"])
    assert risks["unknown_reversibility_tools"] == (["customers.create"] if unknown else [])
    assert risks["host_risk"] == "medium"
    assert risks["minimum_score"] == (5 if irreversible else 1)
    assert risks["unknown"] is unknown
    assert risks["host_authorization"] == "required"
    assert setup.repository.get(setup.run.run_id).metadata[KEY]["risks"] == risks


def test_truthy_malformed_persistent_goal_context_does_not_enable_c5(setup_factory):
    setup = setup_factory(context={"enterprise_cognition": {"enabled": True}})
    report = _report()
    report["intent"] = "persistent_goal"
    report["persistent_goal"] = {"requested": True, "evidence": [setup.run.message]}
    original = _protected(setup.repository.get(setup.run.run_id))
    result = _assess(setup, report)
    assert result["host_facts"]["can_persist_goal"] is False
    assert result["complexity"]["level"] == "C5"
    assert result["complexity"]["status"] == "blocked"
    assert result["complexity"]["strategy"] == "safe_pause"
    assert _protected(setup.repository.get(setup.run.run_id)) == original


@pytest.mark.parametrize("tool_name", ["execute_action", "task_evidence"])
def test_unknown_receipt_observation_uses_metadata_cas_without_reopening_execution(
    setup_factory, tool_name
):
    setup = setup_factory()
    binding, receipt, arguments = _record_unknown_write(setup)
    original = copy.deepcopy(receipt)
    before = setup.repository.get(setup.run.run_id)
    assert before.metadata["non_retryable"] is True
    assert before.metadata["xiaox_runtime"]["calls"]["original-write"]["state"] == "unknown"
    observed = observe_complexity(setup.bridge, binding, tool_name, receipt)
    assert {key: value for key, value in observed.items() if key != "complexity"} == original
    assert receipt == original
    assert observed["complexity"]["reassessment_required"] is True
    after = setup.repository.get(setup.run.run_id)
    assert after.status == before.status == "unknown"
    assert after.metadata == {
        **before.metadata,
        "task_complexity_reassessment": {
            "reason": "original_effect_requires_reconciliation",
            "observation_digest": observation_identity(before),
        },
    }
    assert after.final_output == before.final_output
    assert _assessment_events(after) == _assessment_events(before)
    with pytest.raises(XiaoxBindingError) as exc:
        setup.bridge.invoke(setup.grant.mcp_token, "execute_action", arguments)
    assert exc.value.code == "reconciliation_required"
    assert setup.repository.get(setup.run.run_id).metadata == after.metadata
    assert len(setup.repository.list_recent()) == 1


def test_stale_generation_cannot_mark_new_generation_for_reassessment(setup_factory):
    setup = setup_factory()
    binding = setup.store.get(setup.run.run_id)
    setup.store.close(setup.run.run_id, generation=binding.metadata["generation"])
    fresh = setup.store.create(
        setup.run.run_id,
        allowed_actions=binding.metadata["allowed_actions"],
        runtime_config=binding.metadata["runtime_config"],
    )
    before = setup.repository.get(setup.run.run_id)
    assert fresh.binding.metadata["generation"] == binding.metadata["generation"] + 1
    receipt = {"success": False, "status": "failed", "error_code": "original_tool_failed"}
    result = observe_complexity(setup.bridge, binding, "execute_action", receipt)
    after = setup.repository.get(setup.run.run_id)
    assert after.metadata == before.metadata
    assert "task_complexity_reassessment" not in after.metadata
    assert after.status == before.status
    assert {key: value for key, value in result.items() if key != "complexity"} == receipt


@pytest.mark.parametrize("failure_site", ["read", "cas"])
def test_observation_failure_cannot_replace_committed_unknown_receipt(
    setup_factory, monkeypatch, failure_site
):
    setup = setup_factory()
    binding, receipt, arguments = _record_unknown_write(setup)
    before = setup.repository.get(setup.run.run_id)

    def unavailable(*_args, **_kwargs):
        raise OSError("derived observation unavailable")

    with monkeypatch.context() as patch:
        if failure_site == "read":
            patch.setattr(setup.store, "get", unavailable)
        else:
            patch.setattr(setup.repository, "save_if_unchanged", unavailable)
        assert observe_complexity(setup.bridge, binding, "execute_action", receipt) is receipt
    after = setup.repository.get(setup.run.run_id)
    assert after.to_dict() == before.to_dict()
    with pytest.raises(XiaoxBindingError) as exc:
        setup.bridge.invoke(setup.grant.mcp_token, "execute_action", arguments)
    assert exc.value.code == "reconciliation_required"


def test_explicit_disable_is_frozen_and_emergency_disable_does_not_erase_history(
    setup_factory, monkeypatch
):
    monkeypatch.setenv("FHD_TASK_COMPLEXITY_ENABLED", "0")
    disabled = setup_factory()
    monkeypatch.setenv("FHD_TASK_COMPLEXITY_ENABLED", "1")
    result = disabled.bridge.invoke(disabled.grant.mcp_token, "assess_task", {})
    assert result["status"] == "disabled"
    persisted = disabled.store.get(disabled.run.run_id).run
    assert persisted.metadata[CONFIG_KEY]["enabled"] is False
    assert KEY not in persisted.metadata
    assert recognition_instructions(persisted) == ""
    active = setup_factory()
    _assess(active, _report())
    original = copy.deepcopy(active.store.get(active.run.run_id).run.metadata[KEY])
    monkeypatch.setenv("FHD_TASK_COMPLEXITY_ENABLED", "off")
    assert active.bridge.invoke(active.grant.mcp_token, "assess_task", {})["status"] == "disabled"
    assert active.store.get(active.run.run_id).run.metadata[KEY] == original


def test_sql_reopen_reuses_goal_thread_calls_budget_and_assessment(setup_factory):
    setup = setup_factory()
    setup.store.record_thread(
        setup.run.run_id,
        "sdk-original-thread",
        generation=setup.grant.binding.metadata["generation"],
    )
    before = _protected(setup.store.get(setup.run.run_id).run)
    assert _assess(setup, _report())["complexity"]["level"] == "C1"
    stored = setup.repository.get(setup.run.run_id)
    saved = copy.deepcopy(stored.metadata[KEY])
    assert _protected(stored) == before
    assert stored.metadata["xiaox_runtime"]["tool_invocation_count"] == 1
    assert len(_assessment_events(stored)) == 1
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    bridge = XiaoxToolBridge(reopened, setup.bridge.orchestrator)
    result = bridge.invoke(setup.grant.mcp_token, "assess_task", {})
    restored = reopened.get(setup.run.run_id).run
    assert result["complexity"]["revision"] == 1
    assert restored.metadata[KEY] == saved
    assert _protected(restored) == before
    assert len(setup.repository.list_recent()) == 1


def test_repeated_report_is_idempotent_but_each_mcp_call_uses_original_allowance(setup_factory):
    setup = setup_factory()
    arguments = _arguments(setup, _report())
    first = setup.bridge.invoke(setup.grant.mcp_token, "assess_task", arguments)
    stored = setup.repository.get(setup.run.run_id)
    original, events = copy.deepcopy(stored.metadata[KEY]), _assessment_events(stored)
    again = setup.bridge.invoke(setup.grant.mcp_token, "assess_task", arguments)
    stored = setup.repository.get(setup.run.run_id)
    assert first["complexity"] == again["complexity"]
    assert stored.metadata[KEY] == original
    assert _assessment_events(stored) == events
    assert stored.metadata["xiaox_runtime"]["tool_invocation_count"] == 2
    assert stored.metadata["xiaox_runtime"]["runtime_config"]["max_model_calls"] == 12


def test_stale_revision_and_new_answer_cannot_overwrite_original_assessment(setup_factory):
    setup = setup_factory()
    arguments = _arguments(setup, _report())
    setup.bridge.invoke(setup.grant.mcp_token, "assess_task", arguments)
    original = setup.repository.get(setup.run.run_id)
    stale = copy.deepcopy(arguments)
    stale["assessment"]["dimensions"]["planning"]["score"] = 2
    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(setup.grant.mcp_token, "assess_task", stale)
    assert error.value.code == "complexity_revision_conflict"
    assert setup.repository.get(setup.run.run_id).metadata[KEY] == original.metadata[KEY]
    current_args = _arguments(setup, _report())
    current = setup.repository.get(setup.run.run_id)
    current.events.append(
        RunEvent(
            run_id=current.run_id,
            event_type="runtime.input_answered",
            data={"question": "时间要求？", "answer": "明天完成"},
        )
    )
    setup.repository.save(current)
    result = setup.bridge.invoke(setup.grant.mcp_token, "assess_task", current_args)
    assert result["error_code"] == "complexity_observation_changed"
    assert setup.repository.get(setup.run.run_id).metadata[KEY] == original.metadata[KEY]
    assert len(_assessment_events(setup.repository.get(setup.run.run_id))) == 1


@pytest.mark.parametrize(
    "injected",
    [
        {"host_facts": {"can_delegate": True}},
        {"approved": True},
        {"run_id": "foreign"},
        {"budget": "unlimited"},
    ],
)
def test_mcp_cannot_supply_host_facts_authorization_or_identity(setup_factory, injected):
    setup = setup_factory()
    original = setup.repository.get(setup.run.run_id)
    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(
            setup.grant.mcp_token, "assess_task", {**_arguments(setup, _report()), **injected}
        )
    assert error.value.code == "invalid_arguments"
    saved = setup.repository.get(setup.run.run_id)
    assert saved.metadata[KEY] == original.metadata[KEY]
    assert _protected(saved) == _protected(original)


def test_unknown_assessment_blocks_writes_but_original_read_pipeline_collects_evidence(
    setup_factory, monkeypatch
):
    from app.application.facades.tools_facade import execute_registered_workflow_tool
    from app.db.models.purchase_unit import PurchaseUnit

    setup = setup_factory(inventory_kind="read")
    with setup.actor.factory.begin() as db:
        db.add(PurchaseUnit(unit_name="authorized-read", tenant_id=setup.actor.tenant_id))
    written = _action(setup, "create", params={"unit_name": "must-not-exist"})
    assert written["error_code"] == "complexity_assessment_required"
    assert written["status"] == "not_started"
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.repository.list_recent()) == 1
    seen = []

    def read(tool, action, params):
        runtime = params["_runtime_context"]
        seen.append((tool, action, params["keyword"], runtime["user_id"], runtime["tenant_id"]))
        return execute_registered_workflow_tool(tool, action, params)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", read
    )
    result = _action(setup, "query", call_id="inspect", params={"keyword": "authorized-read"})
    assert result["verified"] is True, result
    assert seen == [
        (
            "customers",
            "query",
            "authorized-read",
            str(setup.actor.user_id),
            str(setup.actor.tenant_id),
        )
    ]
    assert result["complexity"]["level"] is None
    assert len(setup.repository.list_recent()) == 2
    protected = _protected(setup.store.get(setup.run.run_id).run)
    child = setup.repository.get(result["run_id"]).to_dict()
    recognized = _assess(setup, _report(tools=["customers.query"]))
    assert recognized["complexity"]["level"] == "C1"
    assert recognized["complexity"]["reassessment_required"] is False
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory))
    bridge = XiaoxToolBridge(reopened, setup.bridge.orchestrator)
    restored = bridge.invoke(setup.grant.mcp_token, "assess_task", {})
    assert restored["complexity"]["level"] == "C1"
    assert _protected(reopened.get(setup.run.run_id).run) == protected
    assert reopened.repository.get(result["run_id"]).to_dict() == child
    assert len(seen) == 1


def test_c1_high_risk_assessment_preserves_original_approval_and_deduplication(setup_factory):
    setup = setup_factory(inventory_kind="write")
    report = _report(tools=["customers.create"])
    report["dimensions"]["risk"]["score"] = 5
    assessed = _assess(setup, report)
    assert assessed["complexity"]["level"] == "C1"
    assert assessed["complexity"]["risks"]["minimum_score"] == 5
    first = _action(setup, "create", params={"unit_name": "approval-required"})
    assert first["pending_approval"] is True
    assert first["status"] == "waiting_user" and first["verified"] is False
    assert first["tool_calls"] == []
    repeated = _action(
        setup, "create", call_id="new-sdk-id", params={"unit_name": "approval-required"}
    )
    assert repeated["run_id"] == first["run_id"]
    assert repeated["task_id"] == first["task_id"]
    assert len(setup.repository.list_recent()) == 2
    child = setup.repository.get(first["run_id"])
    assert child.metadata["runtime_context"]["parent_run_id"] == setup.run.run_id
    assert child.steps[0].status == "waiting_user"


@pytest.mark.parametrize("linked", [False, True])
def test_host_discovery_accepts_original_plan_graph_next_none_or_node_id(setup_factory, linked):
    nodes = [WorkflowNode("start", "customers", "query", next="a-long-next-id" if linked else None)]
    if linked:
        nodes.append(WorkflowNode("a-long-next-id", "customers", "query"))
    setup = setup_factory(plan=PlanGraph("original-plan", "查询", nodes=nodes))
    result = setup.bridge.invoke(setup.grant.mcp_token, "assess_task", {})
    assert result["host_facts"]["plan_nodes"] == len(nodes)
    assert result["host_facts"]["plan_edges"] == int(linked)
    assert setup.store.get(setup.run.run_id).run.metadata["plan"] == plan_to_dict(
        PlanGraph("original-plan", "查询", nodes=nodes)
    )


def test_racing_answer_is_rechecked_inside_the_original_sql_cas(setup_factory, monkeypatch):
    setup = setup_factory()
    arguments = _arguments(setup, _report())
    update = setup.store.update
    injected = []

    def race(run_id, mutation, **kwargs):
        if mutation.__name__ == "persist" and not injected:
            injected.append(True)
            current = setup.repository.get(run_id)
            current.events.append(
                RunEvent(
                    run_id=run_id,
                    event_type="runtime.input_answered",
                    data={"answer": "新增格式条件"},
                )
            )
            setup.repository.save(current)
        return update(run_id, mutation, **kwargs)

    monkeypatch.setattr(setup.store, "update", race)
    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(setup.grant.mcp_token, "assess_task", arguments)
    assert error.value.code == "complexity_observation_changed"
    saved = setup.repository.get(setup.run.run_id)
    assert saved.metadata[KEY]["revision"] == 0
    assert _assessment_events(saved) == []
    assert len(setup.repository.list_recent()) == 1


def test_reused_assessment_clears_pending_reassessment_without_mutating_old_event(setup_factory):
    setup = setup_factory()
    arguments = _arguments(setup, _report())
    setup.bridge.invoke(setup.grant.mcp_token, "assess_task", arguments)
    stored = setup.repository.get(setup.run.run_id)
    decision, events = copy.deepcopy(stored.metadata[KEY]), _assessment_events(stored)
    setup.store.update(
        setup.run.run_id,
        lambda run, _metadata: run.metadata.update(
            task_complexity_reassessment={"reason": "execution_environment_changed"},
        ),
    )
    assert complexity_view(setup.repository.get(setup.run.run_id))["reassessment_required"] is True
    reused = setup.bridge.invoke(setup.grant.mcp_token, "assess_task", arguments)
    restored = setup.repository.get(setup.run.run_id)
    assert reused["success"] is True and reused["complexity"]["reassessment_required"] is False
    assert "task_complexity_reassessment" not in restored.metadata
    assert restored.metadata[KEY] == decision
    assert _assessment_events(restored) == events


@pytest.mark.parametrize("failure", ["get_tracer", "exporter_exit"])
def test_otel_failure_after_commit_cannot_report_failed_recognition(
    setup_factory, monkeypatch, failure
):
    from opentelemetry import trace

    setup = setup_factory()

    class BrokenSpan:
        def __enter__(self):
            return self

        def set_attribute(self, *_args):
            return None

        def __exit__(self, *_args):
            raise RuntimeError("controlled exporter failure")

    def tracer(_name):
        if failure == "get_tracer":
            raise RuntimeError("controlled tracer failure")
        return SimpleNamespace(start_as_current_span=lambda _name: BrokenSpan())

    monkeypatch.setattr(trace, "get_tracer", tracer)
    result = _assess(setup, _report())
    assert result["success"] is True
    saved = setup.repository.get(setup.run.run_id)
    assert saved.metadata[KEY]["level"] == "C1"
    assert saved.metadata[KEY]["revision"] == 1
    assert len(_assessment_events(saved)) == 1
    assert saved.metadata["xiaox_runtime"]["calls"] == {}
    assert len(setup.repository.list_recent()) == 1


@pytest.mark.parametrize("mismatch", ["none", "owner", "tenant", "hash"])
def test_legacy_attachment_scale_is_read_only_owner_tenant_and_hash_bound(setup_factory, mismatch):
    from app.db.models import EltUpload
    from app.infrastructure.tenant_scope import tenant_scope

    attachment = {
        "source": "owned_elt_upload",
        "metadata": {"upload_id": "old-frozen-upload", "sha256": "a" * 64},
    }
    setup = setup_factory(attachments=[attachment])
    original = copy.deepcopy(
        setup.repository.get(setup.run.run_id).metadata["runtime_goal_contract"]
    )
    with setup.actor.factory.begin() as db:
        db.add(
            EltUpload(
                id="old-frozen-upload",
                owner_user_id=setup.actor.user_id + (1 if mismatch == "owner" else 0),
                tenant_id=setup.actor.tenant_id + (1 if mismatch == "tenant" else 0),
                file_name="original.xlsx",
                suffix=".xlsx",
                size_bytes=23_000_000,
                sha256=("b" if mismatch == "hash" else "a") * 64,
                storage_path="not-read-by-complexity-metadata",
            )
        )

    def upload_snapshot():
        # Test-owned fixture inspection uses its own tenant; the MCP request
        # below still reconstructs only the original actor's authorized scope.
        tenant = setup.actor.tenant_id + (1 if mismatch == "tenant" else 0)
        with tenant_scope(tenant), setup.actor.factory() as db:
            upload = db.get(EltUpload, "old-frozen-upload")
            assert upload is not None
            return {
                column.name: getattr(upload, column.name) for column in EltUpload.__table__.columns
            }

    frozen_upload = upload_snapshot()
    observed = setup.bridge.invoke(setup.grant.mcp_token, "assess_task", {})
    facts = observed["host_facts"]
    recognized = _assess(setup, _report())
    if mismatch == "none":
        assert facts["data_bytes"] == 23_000_000 and facts["data_formats"] == [".xlsx"]
        assert facts["data_coverage_complete"] is True
        assert recognized["complexity"]["level"] == "C2"
    else:
        assert facts["data_bytes"] == 0 and facts["data_formats"] == ["unknown"]
        assert facts["data_coverage_complete"] is False
        assert recognized["complexity"]["level"] is None
        assert recognized["complexity"]["status"] == "unknown"
    assert upload_snapshot() == frozen_upload
    assert setup.repository.get(setup.run.run_id).metadata["runtime_goal_contract"] == original
    assert "size_bytes" not in original["request"]["attachments"][0]["metadata"]


def test_new_user_answer_invalidates_old_assessment_before_any_new_write(setup_factory):
    setup = setup_factory()
    _assess(setup, _report(tools=["customers.create"]))
    saved = setup.repository.get(setup.run.run_id)
    original = copy.deepcopy(saved.metadata[KEY])
    saved.events.append(
        RunEvent(
            run_id=saved.run_id,
            event_type="runtime.input_answered",
            data={
                "question": "还有哪些约束？",
                "answer": "现在先只读查询，不要创建客户",
            },
        )
    )
    setup.repository.save(saved)
    result = _action(setup, "create", params={"unit_name": "must-not-be-created"})
    assert result["error_code"] == "complexity_assessment_required"
    assert result["status"] == "not_started"
    persisted = setup.repository.get(setup.run.run_id)
    assert persisted.metadata[KEY] == original
    assert persisted.metadata["xiaox_runtime"]["calls"] == {}
    assert len(setup.repository.list_recent()) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_real_runtime_reply_completion_reuses_existing_review_without_extra_sdk_turn(
    setup_runtime, monkeypatch, enabled
):
    from app.application.agent_runtime import goal_verifier

    monkeypatch.setenv("FHD_TASK_COMPLEXITY_ENABLED", "1" if enabled else "0")
    invoke, _config = setup_runtime
    store = Store()
    store.run.message = "你好，请简短回复"
    store.declare_goals(kind="reply")
    goal = copy.deepcopy(store.run.metadata["runtime_goal_contract"])
    transport = Transport(store, completed("你好！"))
    original_review = goal_verifier.verify_runtime_goal
    reviews = []

    def counted_review(*args, **kwargs):
        reviews.append(kwargs["output"])
        return original_review(*args, **kwargs)

    monkeypatch.setattr(goal_verifier, "verify_runtime_goal", counted_review)
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))
    assert result["ok"] is True and result["reply_completed"] is True
    assert result["output"] == "你好！"
    assert len(transport.started) == 1 and len(transport.inputs) == 1
    assert reviews == ["你好！"]
    assert store.run.metadata["xiaox_runtime"]["calls"] == {}
    assert result["tool_calls"] == []
    assert store.run.metadata["runtime_goal_verification_task"]["state"] == "verified"
    assert store.run.metadata["runtime_goal_contract"] == goal
    if enabled:
        assessment = store.run.metadata[KEY]
        assert assessment["level"] == "C0" and assessment["strategy"] == "direct_answer"
        assert assessment["source"] == "independent_goal_review"
        assert assessment["confidence_provenance"] == "independent_reply_review_not_probability"
        assert len(_assessment_events(store.run)) == 1
    else:
        assert KEY not in store.run.metadata
        assert _assessment_events(store.run) == []
