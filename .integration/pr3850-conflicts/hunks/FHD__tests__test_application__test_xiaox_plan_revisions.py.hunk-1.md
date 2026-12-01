# FHD__tests__test_application__test_xiaox_plan_revisions.py hunk 1

- start_line: 313
- symbol: `def test_revoked_parent_cannot_publish_an_alternative(bridge_setup, monkeypatch):`
- ours/base/theirs lines: 0/0/284

## base_to_ours

```diff
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,284 @@
+
+
+def _time_budget_bridge(
+    trusted_actor, monkeypatch, tmp_path, *, ledger_factory=None, runtime_config=None
+):
+    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
+    from app.application.agent_runtime.verification_budget import initialize_verification_budget
+    from tests.test_application.test_xiaox_binding import make_binding
+
+    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
+    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "time-budget-usage.json"))
+    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
+    actor = trusted_actor(permissions=["customer.edit", "customer.view", "business_db.read"])
+    ledger_actor = SimpleNamespace(
+        user_id=actor.user_id,
+        context=actor.context,
+        factory=ledger_factory if ledger_factory is not None else actor.factory,
+    )
+    # Authorization remains backed by trusted_actor's real host sessions. Only
+    # the original task ledger and queue use the independently selected database.
+    store, run, grant = make_binding(
+        ledger_actor,
+        runtime_config={"max_active_seconds": 40.0} if runtime_config is None else runtime_config,
+    )
+    store.update(
+        run.run_id,
+        lambda parent, metadata: initialize_verification_budget(
+            parent, metadata, context_window=32000, max_model_calls=24, total_seconds=40.0
+        ),
+    )
+    orchestrator = AgentOrchestrator(
+        repository=store.repository,
+        tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
+    )
+    return SimpleNamespace(
+        actor=actor, store=store, run=run, grant=grant, bridge=XiaoxToolBridge(store, orchestrator)
+    )
+
+
+def _controlled_runtime_clock(monkeypatch):
+    from datetime import UTC, datetime
+
+    clock = [float(int(time.time()))]
+    monkeypatch.setattr(time, "time", lambda: clock[0])
+
+    def iso():
+        return datetime.fromtimestamp(clock[0], UTC).isoformat()
+
+    monkeypatch.setattr("app.application.agent_orchestrator.run_models.utc_now_iso", iso)
+    monkeypatch.setattr("app.application.agent_orchestrator.run_sql_repository.utc_now_iso", iso)
+    monkeypatch.setattr(
+        "app.application.agent_orchestrator.task_execution_sql_repository.utc_now_iso", iso
+    )
+    return clock
+
+
+def test_original_time_budget_survives_revisions_restart_and_new_child(
+    trusted_actor, monkeypatch, tmp_path
+):
+    from datetime import datetime
+
+    from app.application.agent_orchestrator.budget import (
+        record_runtime_time,
+        runtime_time_remaining,
+    )
+    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
+    from app.application.agent_orchestrator.task_execution_sql_repository import (
+        SQLAlchemyTaskExecutionRepository,
+    )
+
+    clock = _controlled_runtime_clock(monkeypatch)
+    setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path)
+    setup.store.update(
+        setup.run.run_id,
+        lambda _run, metadata: record_runtime_time(metadata, clock[0] - 2.0, clock[0]),
+    )
+    child, args, dispatched, _notifications = _failed_native_child(setup, monkeypatch)
+    original_call = child.tool_calls[0].to_dict()
+    original_limit = setup.store.get(setup.run.run_id).metadata["runtime_config"]
+    queue = SQLAlchemyTaskExecutionRepository(session_factory=setup.actor.factory)
+
+    def dispatch(tool, action, params):
+        keyword = params["keyword"]
+        dispatched.append(keyword)
+        clock[0] += {"lookup": 5.0, "refine": 7.0, "finish": 4.0, "later": 6.0}[keyword]
+        if keyword == "refine":
+            return {
+                "success": False,
+                "error_code": "business_rule",
+                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
+            }
+        return {"success": True, "data": [{"unit_name": keyword}]}
+
+    monkeypatch.setattr(
+        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
+    )
+
+    def execute_claim(repository):
+        claim = queue.claim("time-worker", lease_seconds=120.0, run_id=child.run_id)
+        assert claim is not None
+        AgentTaskDispatcher(
+            execution_repository=queue,
+            run_repository=repository,
+            orchestrator_factory=lambda repo: AgentOrchestrator(
+                repository=repo, tool_executor=setup.bridge.orchestrator._tool_executor
+            ),
+        )._execute_claim(claim, "time-worker")
+        return repository.get(child.run_id)
+
+    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
+    first = execute_claim(setup.store.repository)
+    assert first.status == "failed", first.to_dict()
+    prefix = next(call.to_dict() for call in first.tool_calls if call.node_id == "lookup")
+    used = setup.store.reconcile_active_time(setup.run.run_id)
+    assert used.metadata["active_seconds"] == 14.0
+    assert used.metadata["active_reserved_seconds"] == 0.0
+    assert runtime_time_remaining(used.run, used.metadata) == 16.0
+
+    next_args = copy.deepcopy(args)
+    next_args["attempt_id"] = "time-alternative-2"
+    revision = next_args["revision"]
+    revision.update(
+        base_version=1, replacements={"refine": ["finish"]}, output_sources={"refine": "finish"}
+    )
+    revision["nodes"] = [
+        {**revision["nodes"][1], "node_id": "finish", "params": {"keyword": "finish"}}
+    ]
+    revision["contracts"] = {"finish": revision["contracts"]["refine"]}
+    next_args["schema_digests"] = {"finish": args["schema_digests"]["refine"]}
+    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", next_args)
+    queued = queue.get(child.run_id)
+    assert queued is not None
+    assert datetime.fromisoformat(queued.available_at).timestamp() == clock[0]
+    reopened = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
+    resumed = execute_claim(reopened)
+    assert resumed.status == "completed", resumed.to_dict()
+    assert resumed.tool_calls[0].to_dict() == original_call
+    assert next(call.to_dict() for call in resumed.tool_calls if call.node_id == "lookup") == prefix
+    assert resumed.metadata["plan_revision"]["version"] == 2
+    assert len(resumed.metadata["plan_revision"]["attempts"]) == 2
+    store = XiaoxBindingStore(reopened)
+    bridge = XiaoxToolBridge(
+        store,
+        AgentOrchestrator(
+            repository=reopened, tool_executor=setup.bridge.orchestrator._tool_executor
+        ),
+    )
+    receipt = bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
+    assert receipt["verified"] is True
+    assert store.get(setup.run.run_id).metadata["active_seconds"] == 18.0
+    first_cost = reopened.get(child.run_id).metadata.get("ai_cost_units_total", 0)
+
+    later_args = {
+        "tool_id": "customers",
+        "action": "query",
+        "params": {"keyword": "later"},
+        "call_id": "later-original-child",
+    }
+    later = _invoke(bridge, setup.grant.mcp_token, "execute_action", later_args)
+    assert later["verified"] is True and later["run_id"] != child.run_id
+    settled = store.reconcile_active_time(setup.run.run_id)
+    assert settled.metadata["runtime_config"] == original_limit
+    assert settled.metadata["active_seconds"] == 24.0
+    assert settled.metadata["active_reserved_seconds"] == 0.0
+    assert settled.metadata["verification_budget"]["seconds"] == 10.0
+    assert runtime_time_remaining(settled.run, settled.metadata) == 6.0
+    assert runtime_time_remaining(settled.run, settled.metadata, verification=True) == 16.0
+    assert reopened.get(child.run_id).metadata.get("ai_cost_units_total", 0) == first_cost
+    assert settled.run.metadata.get("ai_cost_units_total", 0) == first_cost + reopened.get(
+        later["run_id"]
+    ).metadata.get("ai_cost_units_total", 0)
+    repeated = _invoke(bridge, setup.grant.mcp_token, "execute_action", later_args)
+    assert repeated["run_id"] == later["run_id"]
+    assert store.get(setup.run.run_id).metadata["active_seconds"] == 24.0
+    assert dispatched == ["unavailable", "lookup", "refine", "finish", "later"]
+
+    start = clock[0]
+    clock[0] += 6.0
+    store.update(
+        setup.run.run_id, lambda _run, metadata: record_runtime_time(metadata, start, clock[0])
+    )
+    with pytest.raises(XiaoxBindingError) as error:
+        _invoke(
+            bridge,
+            setup.grant.mcp_token,
+            "execute_action",
+            {**later_args, "call_id": "over-budget", "params": {"keyword": "never"}},
+        )
+    assert error.value.code == "runtime_budget_exhausted"
+    final = store.get(setup.run.run_id)
+    assert final.metadata["active_seconds"] == 30.0
+    assert runtime_time_remaining(final.run, final.metadata, verification=True) == 10.0
+    assert "over-budget" not in final.metadata["calls"]
+    assert dispatched == ["unavailable", "lookup", "refine", "finish", "later"]
+    assert final.run.status == "running"
+
+
+def test_parent_child_overlap_is_one_active_interval(trusted_actor, monkeypatch, tmp_path):
+    from app.application.agent_orchestrator.budget import (
+        record_runtime_time,
+        runtime_time_remaining,
+    )
+
+    clock = _controlled_runtime_clock(monkeypatch)
+    setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path)
+    started = clock[0]
+    setup.store.update(
+        setup.run.run_id,
+        lambda _run, metadata: metadata.update(
+            active_started_at=started,
+            deadline_at=started + 40.0,
+            execution_deadline_at=started + 30.0,
+        ),
+    )
+    clock[0] += 5.0
+    dispatched = []
+
+    def dispatch(tool, action, params):
+        dispatched.append(params["keyword"])
+        clock[0] += 5.0
+        return {"success": True, "data": [{"unit_name": params["keyword"]}]}
+
+    monkeypatch.setattr(
+        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
+    )
+    receipt = _invoke(
+        setup.bridge,
+        setup.grant.mcp_token,
+        "execute_action",
+        {
+            "tool_id": "customers",
+            "action": "query",
+            "params": {"keyword": "overlap"},
+            "call_id": "one",
+        },
+    )
+    assert receipt["verified"] is True
+    current = setup.store.get(setup.run.run_id)
+    assert runtime_time_remaining(current.run, current.metadata) == 20.0
+
+    def finish(_run, metadata):
+        record_runtime_time(metadata, metadata.pop("active_started_at"), clock[0])
+
+    final = setup.store.update(setup.run.run_id, finish)
+    assert final.metadata["active_seconds"] == 10.0
+    assert final.metadata["active_budget"]["measured"] == [[started, started + 10.0]]
+    assert final.metadata["active_reserved_seconds"] == 0.0
+    assert dispatched == ["overlap"]
+
+
+def test_unstarted_approval_wait_does_not_consume_original_active_time(
+    trusted_actor, monkeypatch, tmp_path
+):
+    from app.application.agent_orchestrator.budget import runtime_time_remaining
+
+    clock = _controlled_runtime_clock(monkeypatch)
+    setup = _time_budget_bridge(trusted_actor, monkeypatch, tmp_path)
+    waiting = _invoke(
+        setup.bridge,
+        setup.grant.mcp_token,
+        "execute_action",
+        {
+            "tool_id": "customers",
+            "action": "create",
+            "params": {"unit_name": "waiting for original approval"},
+            "call_id": "approval",
+        },
+    )
+    assert waiting["pending_approval"] is True and waiting["verified"] is False
+    child = setup.store.repository.get(waiting["run_id"])
+    assert child.status == "waiting_user" and child.tool_calls == []
+    assert not ((child.metadata.get("execution") or {}).get("active_time") or {}).get("segments")
+    clock[0] += 600.0
+    reopened = XiaoxBindingStore(
+        SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
+    )
+    binding = reopened.check_current(
+        setup.run.run_id, generation=setup.grant.binding.metadata["generation"]
+    )
+    assert binding.metadata["active_seconds"] == 0.0
+    assert binding.metadata["active_reserved_seconds"] == 0.0
+    assert binding.metadata["active_budget"]["unconfirmed"] == {}
+    assert runtime_time_remaining(binding.run, binding.metadata) == 30.0
+    assert reopened.repository.get(child.run_id).tool_calls == []
```

