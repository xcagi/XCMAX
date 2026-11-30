"""A real tenant-owned customer write after a controlled no-effect rejection."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.redecomposition import recovery_learning_candidate
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.strategy_assessment import candidate_quality
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.domain.task_lifecycle.agent_runtime_results import receipt_verified
from app.domain.task_lifecycle.results import execution_result_proven_not_executed
from app.infrastructure.tenant_scope import tenant_scope
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_tool_execution_deadline import (
    isolated_circuit_state as isolated_circuit_state,
)
from tests.test_application.test_xiaox_tools import _bind_goal, _invoke


@pytest.mark.parametrize(
    "use_strategy", [False, True], ids=["native_revision", "strategy_selected"]
)
def test_customer_replacement_keeps_one_business_write_and_requires_new_approval(
    trusted_actor, monkeypatch, tmp_path, use_strategy
):
    from app.application.agent_orchestrator import tool_executor
    from app.db.models import PurchaseUnit

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
    actor = trusted_actor(permissions=["customer.edit", "customer.view"])
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    parent = AgentRun(str(actor.user_id), "创建闭环验收客户，确保仅一条记录", status="running")
    parent.metadata["runtime_context"] = {**actor.context, "execution_autonomy_level": 3}
    _bind_goal(parent)
    repository.save(parent)
    store = XiaoxBindingStore(repository)
    grant = store.create(parent.run_id)

    def orchestrator(repo):
        return AgentOrchestrator(
            repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
        )

    bridge = XiaoxToolBridge(store, orchestrator(repository))
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue, run_repository=repository, orchestrator_factory=orchestrator
    )

    def execute_claim():
        claim = queue.claim("customer-revision-worker", lease_seconds=30)
        assert claim is not None
        dispatcher._execute_claim(claim, "customer-revision-worker")
        return repository.get(claim.run_id)

    def approve(run_id):
        child = repository.get(run_id)
        token = issue_approval_grant(child, principal_id=str(actor.user_id))["grant"]
        approve_and_enqueue(
            repository,
            queue,
            run_id=run_id,
            token=token,
            principal_id=str(actor.user_id),
            runtime_context=actor.context,
            authenticated_actor_binding=actor.context["_actor_authorization"],
        )
        return execute_claim()

    original_guard = tool_executor._validate_local_mutation_input

    def reject_first(tool, action, params):
        if (tool, action) == ("customers", "create"):
            return {
                "success": False,
                "error_code": "tool_unavailable",
                "message": "injected admission refusal",
            }
        return original_guard(tool, action, params)

    set_agent_run_repository_for_tests(repository)
    try:
        params = {"unit_name": "闭环验收客户"}
        receipt = _invoke(
            bridge,
            grant.mcp_token,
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
        original_call = failed.tool_calls[0].to_dict()
        context = bridge.invoke(
            grant.mcp_token, "task_recovery_context", {"call_id": "original-create"}
        )
        specs = {
            action: bridge.invoke(
                grant.mcp_token,
                "capability_describe",
                {
                    "tool_id": "customers",
                    "action": action,
                },
            )["capability"]
            for action in ("query", "create")
        }
        old_id = failed.steps[0].node_id
        contract = failed.metadata["plan"]["metadata"]["node_contracts"][old_id]
        nodes = [
            {
                "node_id": identity,
                "tool_id": "customers",
                "action": action,
                "params": {"keyword": params["unit_name"]} if action == "query" else params,
                "risk": specs[action]["risk"],
                "idempotent": specs[action]["idempotent"],
                "depends_on": ["inspect"] if action == "create" else [],
            }
            for identity, action in (("inspect", "query"), ("create", "create"))
        ]
        arguments = {
            "call_id": "original-create",
            "attempt_id": "inspect-then-create",
            "revision": {
                "base_version": 0,
                "goal_digest": context["recovery"]["goal_digest"],
                "reason": "Inspect the tenant's current customer data before the requested creation",
                "replacements": {old_id: ["inspect", "create"]},
                "output_sources": {old_id: "create"},
                "nodes": nodes,
                "contracts": {
                    node["node_id"]: {
                        **copy.deepcopy(contract),
                        "output_schema": specs[node["action"]]["output_schema"],
                    }
                    for node in nodes
                },
            },
            "schema_digests": {
                node["node_id"]: specs[node["action"]]["schema_digest"] for node in nodes
            },
        }
        monkeypatch.setattr(
            "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
            lambda: SimpleNamespace(notify=lambda: None),
        )
        if use_strategy:
            context = bridge.invoke(
                grant.mcp_token, "task_recovery_context", {"call_id": "original-create"}
            )
            proposed = bridge.invoke(
                grant.mcp_token,
                "propose_task_strategies",
                {
                    "call_id": "original-create",
                    "batch": {
                        "batch_id": "customer-recovery",
                        "context_digest": context["strategies"]["context_digest"],
                        "candidates": [
                            {
                                "candidate_id": "inspect-then-create",
                                "approach": "Inspect current tenant data before one approved customer creation",
                                "revision": copy.deepcopy(arguments["revision"]),
                                "schema_digests": copy.deepcopy(arguments["schema_digests"]),
                            }
                        ],
                    },
                },
            )
            assert proposed["candidates"][0]["status"] == "viable", proposed
            assert repository.get(failed.run_id).tool_calls[0].to_dict() == original_call
            arguments.update(
                strategy_candidate_id="inspect-then-create",
                selection_reason="The candidate preserves the original creation goal and checks current tenant data before approval.",
            )
        revised = bridge.invoke(grant.mcp_token, "revise_task_plan", arguments)
        assert revised["revision_committed"] is True
        waiting = execute_claim()
        assert waiting.status == "waiting_user"
        with tenant_scope(actor.tenant_id), actor.factory() as db:
            assert (
                db.query(PurchaseUnit)
                .filter_by(tenant_id=actor.tenant_id, unit_name=params["unit_name"])
                .count()
                == 0
            )
        completed = approve(failed.run_id)
        assert completed.status == "completed", (
            completed.status,
            completed.error,
            [
                (step.node_id, step.error, step.output)
                for step in completed.steps
                if step.status == "failed"
            ],
        )
        [row] = store.receipt_snapshot(parent.run_id)
        assert receipt_verified(row), row
        assert completed.tool_calls[0].to_dict() == original_call
        with tenant_scope(actor.tenant_id), actor.factory() as db:
            assert (
                db.query(PurchaseUnit)
                .filter_by(tenant_id=actor.tenant_id, unit_name=params["unit_name"])
                .count()
                == 1
            )
        assert bridge.invoke(grant.mcp_token, "revise_task_plan", arguments)["replayed"] is True
        assert repository.get(parent.run_id).status == "running"
        assert len(repository.get(failed.run_id).tool_calls) == 3
        if use_strategy:
            reopened = SQLAlchemyAgentRunRepository(
                session_factory=actor.factory, auto_create=False
            )
            persisted = reopened.get(failed.run_id)
            quality = candidate_quality(persisted)
            assert quality["counts"]["committed"] == 1
            assert quality["observed_outcome"] == "verified_local_effect"
            assert quality["verified_replacement_call_ids"]
            learning = recovery_learning_candidate(persisted)
            assert learning["source"]["run_id"] == failed.run_id
            assert learning["source"]["owner_id"] == str(actor.user_id)
            assert learning["source"]["tenant_id"] == str(actor.tenant_id)
            assert learning["source"]["strategy_quality"] == quality
            assert (
                learning["source"]["verified_replacement_call_ids"]
                == quality["verified_replacement_call_ids"]
            )
            assert learning["stage"] == "proposed"
            assert learning["acceptance"] == "BLOCKED"
            assert (
                learning["blocked_reason"] == "independent_holdout_and_release_authority_required"
            )
            assert learning["automatically_applied"] is False
    finally:
        set_agent_run_repository_for_tests(None)
