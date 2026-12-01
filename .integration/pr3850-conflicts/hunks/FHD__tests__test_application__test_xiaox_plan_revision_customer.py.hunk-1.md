# FHD__tests__test_application__test_xiaox_plan_revision_customer.py hunk 1

- start_line: 1
- symbol: ``
- ours/base/theirs lines: 262/0/504

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,262 @@
+"""A real tenant-owned customer write after a controlled no-effect rejection."""
+
+from __future__ import annotations
+
+import copy
+from types import SimpleNamespace
+
+import pytest
+
+from app.application.agent_orchestrator import set_agent_run_repository_for_tests
+from app.application.agent_orchestrator.approval_grant import issue_approval_grant
+from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
+from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
+from app.application.agent_orchestrator.redecomposition import recovery_learning_candidate
+from app.application.agent_orchestrator.run_models import AgentRun
+from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
+from app.application.agent_orchestrator.strategy_assessment import candidate_quality
+from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
+from app.application.agent_orchestrator.task_execution_sql_repository import (
+    SQLAlchemyTaskExecutionRepository,
+)
+from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
+from app.domain.task_lifecycle.agent_runtime_results import receipt_verified
+from app.domain.task_lifecycle.results import execution_result_proven_not_executed
+from app.infrastructure.tenant_scope import tenant_scope
+from app.infrastructure.xiaox.binding import XiaoxBindingStore
+from app.infrastructure.xiaox.tools import XiaoxToolBridge
+from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
+from tests.test_application.test_tool_execution_deadline import (
+    isolated_circuit_state as isolated_circuit_state,
+)
+from tests.test_application.test_xiaox_tools import _bind_goal, _invoke
+
+
+@pytest.mark.parametrize(
+    "use_strategy", [False, True], ids=["native_revision", "strategy_selected"]
+)
+def test_customer_replacement_keeps_one_business_write_and_requires_new_approval(
+    trusted_actor, monkeypatch, tmp_path, use_strategy
+):
+    from app.application.agent_orchestrator import tool_executor
+    from app.db.models import PurchaseUnit
+
+    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
+    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
+    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
+    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
+    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
+    actor = trusted_actor(permissions=["customer.edit", "customer.view"])
+    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
+    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
+    parent = AgentRun(str(actor.user_id), "创建闭环验收客户，确保仅一条记录", status="running")
+    parent.metadata["runtime_context"] = {**actor.context, "execution_autonomy_level": 3}
+    _bind_goal(parent)
+    repository.save(parent)
+    store = XiaoxBindingStore(repository)
+    grant = store.create(parent.run_id)
+
+    def orchestrator(repo):
+        return AgentOrchestrator(
+            repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
+        )
+
+    bridge = XiaoxToolBridge(store, orchestrator(repository))
+    dispatcher = AgentTaskDispatcher(
+        execution_repository=queue, run_repository=repository, orchestrator_factory=orchestrator
+    )
+
+    def execute_claim():
+        claim = queue.claim("customer-revision-worker", lease_seconds=30)
+        assert claim is not None
+        dispatcher._execute_claim(claim, "customer-revision-worker")
+        return repository.get(claim.run_id)
+
+    def approve(run_id):
+        child = repository.get(run_id)
+        token = issue_approval_grant(child, principal_id=str(actor.user_id))["grant"]
+        approve_and_enqueue(
+            repository,
+            queue,
+            run_id=run_id,
+            token=token,
+            principal_id=str(actor.user_id),
+            runtime_context=actor.context,
+            authenticated_actor_binding=actor.context["_actor_authorization"],
+        )
+        return execute_claim()
+
+    original_guard = tool_executor._validate_local_mutation_input
+
+    def reject_first(tool, action, params):
+        if (tool, action) == ("customers", "create"):
+            return {
+                "success": False,
+                "error_code": "tool_unavailable",
+                "message": "injected admission refusal",
+            }
+        return original_guard(tool, action, params)
+
+    set_agent_run_repository_for_tests(repository)
+    try:
+        params = {"unit_name": "闭环验收客户"}
+        receipt = _invoke(
+            bridge,
+            grant.mcp_token,
+            "execute_action",
+            {
+                "tool_id": "customers",
+                "action": "create",
+                "params": params,
+                "call_id": "original-create",
+            },
+        )
+        assert receipt["pending_approval"] is True
+        with monkeypatch.context() as injection:
+            injection.setattr(tool_executor, "_validate_local_mutation_input", reject_first)
+            failed = approve(receipt["run_id"])
+        assert execution_result_proven_not_executed(failed.steps[0].output)
+        original_call = failed.tool_calls[0].to_dict()
+        context = bridge.invoke(
+            grant.mcp_token, "task_recovery_context", {"call_id": "original-create"}
+        )
+        specs = {
+            action: bridge.invoke(
+                grant.mcp_token,
+                "capability_describe",
+                {
+                    "tool_id": "customers",
+                    "action": action,
+                },
+            )["capability"]
+            for action in ("query", "create")
+        }
+        old_id = failed.steps[0].node_id
+        contract = failed.metadata["plan"]["metadata"]["node_contracts"][old_id]
+        nodes = [
+            {
+                "node_id": identity,
+                "tool_id": "customers",
+                "action": action,
+                "params": {"keyword": params["unit_name"]} if action == "query" else params,
+                "risk": specs[action]["risk"],
+                "idempotent": specs[action]["idempotent"],
+                "depends_on": ["inspect"] if action == "create" else [],
+            }
+            for identity, action in (("inspect", "query"), ("create", "create"))
+        ]
+        arguments = {
+            "call_id": "original-create",
+            "attempt_id": "inspect-then-create",
+            "revision": {
+                "base_version": 0,
+                "goal_digest": context["recovery"]["goal_digest"],
+                "reason": "Inspect the tenant's current customer data before the requested creation",
+                "replacements": {old_id: ["inspect", "create"]},
+                "output_sources": {old_id: "create"},
+                "nodes": nodes,
+                "contracts": {
+                    node["node_id"]: {
+                        **copy.deepcopy(contract),
+                        "output_schema": specs[node["action"]]["output_schema"],
+                    }
+                    for node in nodes
+                },
+            },
+            "schema_digests": {
+                node["node_id"]: specs[node["action"]]["schema_digest"] for node in nodes
+            },
+        }
+        monkeypatch.setattr(
+            "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
+            lambda: SimpleNamespace(notify=lambda: None),
+        )
+        if use_strategy:
+            context = bridge.invoke(
+                grant.mcp_token, "task_recovery_context", {"call_id": "original-create"}
+            )
+            proposed = bridge.invoke(
+                grant.mcp_token,
+                "propose_task_strategies",
+                {
+                    "call_id": "original-create",
+                    "batch": {
+                        "batch_id": "customer-recovery",
+                        "context_digest": context["strategies"]["context_digest"],
+                        "candidates": [
+                            {
+                                "candidate_id": "inspect-then-create",
+                                "approach": "Inspect current tenant data before one approved customer creation",
+                                "revision": copy.deepcopy(arguments["revision"]),
+                                "schema_digests": copy.deepcopy(arguments["schema_digests"]),
+                            }
+                        ],
+                    },
+                },
+            )
+            assert proposed["candidates"][0]["status"] == "viable", proposed
+            assert repository.get(failed.run_id).tool_calls[0].to_dict() == original_call
+            arguments.update(
+                strategy_candidate_id="inspect-then-create",
+                selection_reason="The candidate preserves the original creation goal and checks current tenant data before approval.",
+            )
+        revised = bridge.invoke(grant.mcp_token, "revise_task_plan", arguments)
+        assert revised["revision_committed"] is True
+        waiting = execute_claim()
+        assert waiting.status == "waiting_user"
+        with tenant_scope(actor.tenant_id), actor.factory() as db:
+            assert (
+                db.query(PurchaseUnit)
+                .filter_by(tenant_id=actor.tenant_id, unit_name=params["unit_name"])
+                .count()
+                == 0
+            )
+        completed = approve(failed.run_id)
+        assert completed.status == "completed", (
+            completed.status,
+            completed.error,
+            [
+                (step.node_id, step.error, step.output)
+                for step in completed.steps
+                if step.status == "failed"
+            ],
+        )
+        [row] = store.receipt_snapshot(parent.run_id)
+        assert receipt_verified(row), row
+        assert completed.tool_calls[0].to_dict() == original_call
+        with tenant_scope(actor.tenant_id), actor.factory() as db:
+            assert (
+                db.query(PurchaseUnit)
+                .filter_by(tenant_id=actor.tenant_id, unit_name=params["unit_name"])
+                .count()
+                == 1
+            )
+        assert bridge.invoke(grant.mcp_token, "revise_task_plan", arguments)["replayed"] is True
+        assert repository.get(parent.run_id).status == "running"
+        assert len(repository.get(failed.run_id).tool_calls) == 3
+        if use_strategy:
+            reopened = SQLAlchemyAgentRunRepository(
+                session_factory=actor.factory, auto_create=False
+            )
+            persisted = reopened.get(failed.run_id)
+            quality = candidate_quality(persisted)
+            assert quality["counts"]["committed"] == 1
+            assert quality["observed_outcome"] == "verified_local_effect"
+            assert quality["verified_replacement_call_ids"]
+            learning = recovery_learning_candidate(persisted)
+            assert learning["source"]["run_id"] == failed.run_id
+            assert learning["source"]["owner_id"] == str(actor.user_id)
+            assert learning["source"]["tenant_id"] == str(actor.tenant_id)
+            assert learning["source"]["strategy_quality"] == quality
+            assert (
+                learning["source"]["verified_replacement_call_ids"]
+                == quality["verified_replacement_call_ids"]
+            )
+            assert learning["stage"] == "proposed"
+            assert learning["acceptance"] == "BLOCKED"
+            assert (
+                learning["blocked_reason"] == "independent_holdout_and_release_authority_required"
+            )
+            assert learning["automatically_applied"] is False
+    finally:
+        set_agent_run_repository_for_tests(None)
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,504 @@
+"""Real business writes, approvals and independent receipts after a no-effect failure."""
+
+from __future__ import annotations
+
+import copy
+from decimal import Decimal
+from types import SimpleNamespace
+
+import pytest
+
+from app.application.agent_orchestrator import set_agent_run_repository_for_tests
+from app.application.agent_orchestrator.approval_grant import issue_approval_grant
+from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
+from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
+from app.application.agent_orchestrator.redecomposition import recovery_learning_candidate
+from app.application.agent_orchestrator.run_models import AgentRun
+from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
+from app.application.agent_orchestrator.strategy_assessment import candidate_quality
+from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
+from app.application.agent_orchestrator.task_execution_sql_repository import (
+    SQLAlchemyTaskExecutionRepository,
+)
+from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
+from app.domain.task_lifecycle.agent_runtime_results import receipt_verified
+from app.domain.task_lifecycle.results import execution_result_proven_not_executed
+from app.infrastructure.tenant_scope import tenant_scope
+from app.infrastructure.xiaox.binding import XiaoxBindingStore
+from app.infrastructure.xiaox.tools import XiaoxToolBridge
+from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
+from tests.fixtures.xiaox_goal_review import (
+    complete_original_goal,
+    goal,
+    original_goal_runtime_config,
+    review,
+)
+from tests.test_application.test_tool_execution_deadline import (
+    isolated_circuit_state as isolated_circuit_state,
+)
+from tests.test_application.test_xiaox_tools import _bind_goal, _invoke
+
+
+def _exercise_business_replacement(
+    trusted_actor,
+    monkeypatch,
+    tmp_path,
+    *,
+    inventory,
+    use_strategy=False,
+    actor=None,
+    customer_name="闭环验收客户",
+    fail_replacement=False,
+    replacement_failure_mode="no_effect",
+):
+    from app.application.agent_orchestrator import tool_executor
+    from app.db.models import (
+        InventoryLedger,
+        InventoryTransaction,
+        Product,
+        PurchaseUnit,
+        Warehouse,
+    )
+
+    tmp_path.mkdir(parents=True, exist_ok=True)
+
+    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
+    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
+    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
+    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
+    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
+    actor = actor or trusted_actor(
+        permissions=(
+            ["tool.inventory.stock_in", "tool.inventory.query_transactions"]
+            if inventory
+            else ["customer.edit", "customer.view"]
+        )
+    )
+    tool_id = "inventory" if inventory else "customers"
+    read_action, write_action = (
+        ("query_transactions", "stock_in") if inventory else ("query", "create")
+    )
+    params = {"unit_name": customer_name}
+    read_params = {"keyword": customer_name}
+    if inventory:
+        identities = {}
+        for tenant in (actor.tenant_id, actor.tenant_id + 1):
+            with tenant_scope(tenant), actor.factory.begin() as db:
+                product = Product(name="闭环验收产品", model_number="RECOVERY-SKU")
+                warehouse = Warehouse(
+                    code=f"RECOVERY-{tenant}", name="闭环验收仓库", status="active"
+                )
+                db.add_all([product, warehouse])
+                db.flush()
+                identities[tenant] = (product.id, warehouse.id)
+        product_id, warehouse_id = identities[actor.tenant_id]
+        read_params = {"product_id": product_id, "warehouse_id": warehouse_id}
+        params = {**read_params, "quantity": 3}
+
+    def assert_business_count(expected):
+        for tenant in (actor.tenant_id, actor.tenant_id + 1):
+            with tenant_scope(tenant), actor.factory() as db:
+                count = expected if tenant == actor.tenant_id else 0
+                if inventory:
+                    product_id, warehouse_id = identities[tenant]
+                    rows = (
+                        db.query(InventoryTransaction)
+                        .filter_by(
+                            tenant_id=tenant, product_id=product_id, warehouse_id=warehouse_id
+                        )
+                        .all()
+                    )
+                    assert len(rows) == count
+                    ledgers = (
+                        db.query(InventoryLedger)
+                        .filter_by(
+                            tenant_id=tenant, product_id=product_id, warehouse_id=warehouse_id
+                        )
+                        .all()
+                    )
+                    assert len(ledgers) == count
+                    if count:
+                        [movement], [ledger] = rows, ledgers
+                        assert movement.transaction_type == "in"
+                        assert movement.quantity == Decimal("3")
+                        assert movement.before_quantity == Decimal("0")
+                        assert movement.after_quantity == Decimal("3")
+                        assert movement.ledger_id == ledger.id
+                        assert ledger.quantity == ledger.available_quantity == Decimal("3")
+                        assert ledger.reserved_quantity == Decimal("0")
+                else:
+                    assert (
+                        db.query(PurchaseUnit)
+                        .filter_by(tenant_id=tenant, unit_name=customer_name)
+                        .count()
+                        == count
+                    )
+
+    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
+    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
+    parent = AgentRun(
+        str(actor.user_id),
+        "为闭环验收产品入库3件，确保仅一条流水"
+        if inventory
+        else f"创建{customer_name}，确保仅一条记录",
+        status="running",
+    )
+    parent.metadata["runtime_context"] = {**actor.context, "execution_autonomy_level": 3}
+    _bind_goal(parent)
+    repository.save(parent)
+    store = XiaoxBindingStore(repository)
+    goal_runtime = original_goal_runtime_config(tmp_path / "goal-runtime")
+    grant = store.create(parent.run_id, runtime_config=goal_runtime.runtime_config)
+
+    def orchestrator(repo):
+        return AgentOrchestrator(
+            repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
+        )
+
+    bridge = XiaoxToolBridge(store, orchestrator(repository))
+    dispatcher = AgentTaskDispatcher(
+        execution_repository=queue, run_repository=repository, orchestrator_factory=orchestrator
+    )
+
+    def execute_claim():
+        claim = queue.claim("customer-revision-worker", lease_seconds=30)
+        assert claim is not None
+        dispatcher._execute_claim(claim, "customer-revision-worker")
+        return repository.get(claim.run_id)
+
+    def approve(run_id):
+        child = repository.get(run_id)
+        token = issue_approval_grant(child, principal_id=str(actor.user_id))["grant"]
+        approve_and_enqueue(
+            repository,
+            queue,
+            run_id=run_id,
+            token=token,
+            principal_id=str(actor.user_id),
+            runtime_context=actor.context,
+            authenticated_actor_binding=actor.context["_actor_authorization"],
+        )
+        return execute_claim()
+
+    original_guard = tool_executor._validate_local_mutation_input
+
+    def reject_first(tool, action, params):
+        if (tool, action) == (tool_id, write_action):
+            return {
+                "success": False,
+                "error_code": "tool_unavailable",
+                "message": "injected admission refusal",
+            }
+        return original_guard(tool, action, params)
+
+    set_agent_run_repository_for_tests(repository)
+    try:
+        receipt = _invoke(
+            bridge,
+            grant.mcp_token,
+            "execute_action",
+            {
+                "tool_id": tool_id,
+                "action": write_action,
+                "params": params,
+                "call_id": "original-create",
+            },
+        )
+        assert receipt["pending_approval"] is True
+        with monkeypatch.context() as injection:
+            injection.setattr(tool_executor, "_validate_local_mutation_input", reject_first)
+            failed = approve(receipt["run_id"])
+        assert execution_result_proven_not_executed(failed.steps[0].output)
+        original_call = failed.tool_calls[0].to_dict()
+        context = bridge.invoke(
+            grant.mcp_token, "task_recovery_context", {"call_id": "original-create"}
+        )
+        specs = {
+            action: bridge.invoke(
+                grant.mcp_token,
+                "capability_describe",
+                {
+                    "tool_id": tool_id,
+                    "action": action,
+                },
+            )["capability"]
+            for action in (read_action, write_action)
+        }
+        old_id = failed.steps[0].node_id
+        contract = failed.metadata["plan"]["metadata"]["node_contracts"][old_id]
+        nodes = [
+            {
+                "node_id": identity,
+                "tool_id": tool_id,
+                "action": action,
+                "params": read_params if action == read_action else params,
+                "risk": specs[action]["risk"],
+                "idempotent": specs[action]["idempotent"],
+                "depends_on": ["inspect"] if action == write_action else [],
+            }
+            for identity, action in (("inspect", read_action), ("create", write_action))
+        ]
+        arguments = {
+            "call_id": "original-create",
+            "attempt_id": "inspect-then-create",
+            "revision": {
+                "base_version": 0,
+                "goal_digest": context["recovery"]["goal_digest"],
+                "reason": "Inspect the tenant's current business data before the requested write",
+                "replacements": {old_id: ["inspect", "create"]},
+                "output_sources": {old_id: "create"},
+                "nodes": nodes,
+                "contracts": {
+                    node["node_id"]: {
+                        **copy.deepcopy(contract),
+                        "output_schema": specs[node["action"]]["output_schema"],
+                    }
+                    for node in nodes
+                },
+            },
+            "schema_digests": {
+                node["node_id"]: specs[node["action"]]["schema_digest"] for node in nodes
+            },
+        }
+        monkeypatch.setattr(
+            "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
+            lambda: SimpleNamespace(notify=lambda: None),
+        )
+        if use_strategy:
+            context = bridge.invoke(
+                grant.mcp_token, "task_recovery_context", {"call_id": "original-create"}
+            )
+            proposed = bridge.invoke(
+                grant.mcp_token,
+                "propose_task_strategies",
+                {
+                    "call_id": "original-create",
+                    "batch": {
+                        "batch_id": "customer-recovery",
+                        "context_digest": context["strategies"]["context_digest"],
+                        "candidates": [
+                            {
+                                "candidate_id": "inspect-then-create",
+                                "approach": "Inspect current tenant data before one approved business write",
+                                "revision": copy.deepcopy(arguments["revision"]),
+                                "schema_digests": copy.deepcopy(arguments["schema_digests"]),
+                            }
+                        ],
+                    },
+                },
+            )
+            assert proposed["candidates"][0]["status"] == "viable", proposed
+            assert repository.get(failed.run_id).tool_calls[0].to_dict() == original_call
+            arguments.update(
+                strategy_candidate_id="inspect-then-create",
+                selection_reason="The candidate preserves the original write goal and checks current tenant data before approval.",
+            )
+        recovery_context = copy.deepcopy(context)
+        revised = bridge.invoke(grant.mcp_token, "revise_task_plan", arguments)
+        assert revised["revision_committed"] is True
+        published = repository.get(failed.run_id)
+        waiting = execute_claim()
+        assert waiting.status == "waiting_user"
+        assert_business_count(0)
+        if fail_replacement:
+            assert replacement_failure_mode in {"no_effect", "unknown", "qc_rejected"}
+            from app.application.customer_creation_receipt import CUSTOMER_CREATE_RECEIPTS
+            from app.application.facades import tools_facade
+            from app.domain.task_lifecycle.control import SessionBook
+            from app.domain.task_lifecycle.results import execution_result_outcome_unknown
+
+            actual_dispatch = tools_facade.execute_registered_workflow_tool
+            actual_read = SessionBook.get
+            written, unavailable_reads = [], []
+
+            def dispatch_then_lose_receipt(tool, action, arguments):
+                output = actual_dispatch(tool, action, arguments)
+                if (tool, action) == (tool_id, write_action):
+                    assert output["success"] is True, output
+                    data = output.get("data") or {}
+                    customer_id = output.get("id", data.get("id"))
+                    assert type(customer_id) is int
+                    written.append(customer_id)
+                    if replacement_failure_mode == "unknown":
+                        # The real transaction committed. Only its response is
+                        # lost; the original executor must preserve uncertainty.
+                        raise ConnectionError(
+                            "injected response loss after the real business write"
+                        )
+                return output
+
+            def lose_independent_readback(book, module, tenant, task_id):
+                receipt = actual_read(book, module, tenant, task_id)
+                if (
+                    module == CUSTOMER_CREATE_RECEIPTS
+                    and str(tenant) == str(actor.tenant_id)
+                    and written
+                    and receipt.get("customer_id") == written[0]
+                ):
+                    # Read the original SQL proof, then lose that read response.
+                    # The production verifier determines its own refusal; no
+                    # accepted/failed verification report is supplied by the test.
+                    unavailable_reads.append(task_id)
+                    raise ConnectionError("injected independent receipt readback loss")
+                return receipt
+
+            with monkeypatch.context() as injection:
+                if replacement_failure_mode == "no_effect":
+                    injection.setattr(tool_executor, "_validate_local_mutation_input", reject_first)
+                else:
+                    assert inventory is False, (
+                        "these fault ports bind the original customer receipt"
+                    )
+                    injection.setattr(
+                        tools_facade,
+                        "execute_registered_workflow_tool",
+                        dispatch_then_lose_receipt,
+                    )
+                    if replacement_failure_mode == "qc_rejected":
+                        injection.setattr(SessionBook, "get", lose_independent_readback)
+                completed = approve(failed.run_id)
+            latest_call = completed.tool_calls[-1]
+            if replacement_failure_mode == "no_effect":
+                assert completed.status == "failed", (completed.error, completed.final_output)
+                assert execution_result_proven_not_executed(latest_call.output)
+            else:
+                assert completed.status == "blocked", (completed.error, completed.final_output)
+                assert len(written) == 1
+                assert not execution_result_proven_not_executed(latest_call.output)
+                assert latest_call.metadata["verification"]["accepted"] is False
+                if replacement_failure_mode == "unknown":
+                    assert execution_result_outcome_unknown(
+                        latest_call.output, include_execution=True
+                    )
+                    assert (
+                        completed.metadata["recovery"]["state"] == "manual_reconciliation_required"
+                    )
+                    assert latest_call.status == "failed"
+                else:
+                    assert unavailable_reads
+                    assert latest_call.status == "completed"
+                    assert latest_call.output["success"] is True
+                    assert latest_call.metadata["verification"]["status"] == "inconclusive"
+                    assert (
+                        latest_call.metadata["verification"]["code"] == "result_receipt_unavailable"
+                    )
+                [row] = store.receipt_snapshot(parent.run_id)
+                assert not receipt_verified(row), row
+                assert queue.claim("forbidden-business-replay", lease_seconds=30) is None
+            assert completed.tool_calls[0].to_dict() == original_call
+            assert len(completed.tool_calls) == 3
+            assert_business_count(0 if replacement_failure_mode == "no_effect" else 1)
+            assert repository.get(parent.run_id).status == "running"
+            return SimpleNamespace(
+                actor=actor,
+                repository=repository,
+                parent=parent,
+                failed=failed,
+                completed=completed,
+                published=published,
+                recovery_context=recovery_context,
+            )
+        completed = approve(failed.run_id)
+        assert completed.status == "completed", (
+            completed.status,
+            completed.error,
+            [
+                (step.node_id, step.error, step.output)
+                for step in completed.steps
+                if step.status == "failed"
+            ],
+        )
+        [row] = store.receipt_snapshot(parent.run_id)
+        assert receipt_verified(row), row
+        assert completed.tool_calls[0].to_dict() == original_call
+        assert_business_count(1)
+        assert bridge.invoke(grant.mcp_token, "revise_task_plan", arguments)["replayed"] is True
+        assert_business_count(1)
+        assert repository.get(parent.run_id).status == "running"
+        assert len(repository.get(failed.run_id).tool_calls) == 3
+        if use_strategy:
+            reopened = SQLAlchemyAgentRunRepository(
+                session_factory=actor.factory, auto_create=False
+            )
+            persisted = reopened.get(failed.run_id)
+            quality = candidate_quality(persisted)
+            assert quality["counts"]["committed"] == 1
+            assert quality["observed_outcome"] == "verified_local_effect"
+            assert quality["verified_replacement_call_ids"]
+            learning = recovery_learning_candidate(persisted)
+            assert learning["source"]["run_id"] == failed.run_id
+            assert learning["source"]["owner_id"] == str(actor.user_id)
+            assert learning["source"]["tenant_id"] == str(actor.tenant_id)
+            assert learning["source"]["strategy_quality"] == quality
+            assert (
+                learning["source"]["verified_replacement_call_ids"]
+                == quality["verified_replacement_call_ids"]
+            )
+            assert learning["stage"] == "proposed"
+            assert learning["acceptance"] == "BLOCKED"
+            assert (
+                learning["blocked_reason"] == "independent_holdout_and_release_authority_required"
+            )
+            assert learning["automatically_applied"] is False
+
+        def review_original(prompt):
+            [observed] = prompt["evidence"]
+            assert observed["evidence_id"] == completed.run_id
+            assert observed["receipt"]["verified"] is True
+            assert observed["receipt"]["tool_calls"][-1]["action"] == write_action
+            return review(
+                goal(parent.message, kind="write", evidence_ids=[completed.run_id]),
+                goal(
+                    "确保仅一条流水" if inventory else "确保仅一条记录",
+                    goal_id="no-duplicate",
+                    kind="constraint",
+                    evidence_ids=[completed.run_id],
+                ),
+            )
+
+        final = complete_original_goal(
+            SimpleNamespace(
+                repository=repository, store=store, parent=parent, goal_runtime=goal_runtime
+            ),
+            monkeypatch,
+            output="原业务写入和唯一性已从当前租户数据库独立核对。",
+            reviewer=review_original,
+        )
+        assert final.result["business_completed"] is True, final.result
+        assert final.parent.status == "completed"
+        assert final.result["goal_coverage"]["completed"] is True
+        assert (
+            final.result["goal_coverage"]["required"] == final.result["goal_coverage"]["verified"]
+        )
+        assert final.parent.metadata["runtime_goal_verification"]["accepted"] is True
+        assert len(final.prompts) == 1
+        assert_business_count(1)
+        return SimpleNamespace(
+            actor=actor,
+            repository=repository,
+            parent=final.parent,
+            failed=failed,
+            completed=completed,
+            published=published,
+            recovery_context=recovery_context,
+            goal_result=final.result,
+        )
+    finally:
+        set_agent_run_repository_for_tests(None)
+
+
+@pytest.mark.parametrize(
+    "use_strategy", [False, True], ids=["native_revision", "strategy_selected"]
+)
+def test_customer_replacement_keeps_one_business_write_and_requires_new_approval(
+    trusted_actor, monkeypatch, tmp_path, use_strategy
+):
+    _exercise_business_replacement(
+        trusted_actor, monkeypatch, tmp_path, inventory=False, use_strategy=use_strategy
+    )
+
+
+def test_inventory_replacement_updates_real_erp_ledger_once_and_preserves_tenant(
+    trusted_actor, monkeypatch, tmp_path
+):
+    _exercise_business_replacement(trusted_actor, monkeypatch, tmp_path, inventory=True)
```

