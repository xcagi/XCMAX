"""失败补偿：受信补偿声明、逆序执行、输出取值与服务端开关。"""

from __future__ import annotations

import copy

import pytest

from app.application.agent_orchestrator.compensation import (
    apply_failure_compensations,
    compensation_enabled,
    execute_authorized_compensation,
    run_compensations,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.workflow.workflow_types import PlanGraph


def _run(*steps: AgentStep, metadata: dict | None = None) -> AgentRun:
    run = AgentRun(
        user_id="7", message="demo", steps=list(steps), status="failed", error="original failure"
    )
    run.metadata.update(metadata or {})
    for step in steps:
        if step.status == "completed":
            step.output = {"success": True, **step.output}
            _seal_receipt(run, step)
    return run


@pytest.fixture(autouse=True)
def independent_readback(monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **kwargs: {
            "status": "verified",
            "code": "test_readback",
            "checks": [
                {
                    "check_id": "readback",
                    "status": "passed",
                    "source": "separate_test_store",
                    "evidence": {"version": 1},
                }
            ],
        },
    )


def _seal_receipt(run, step):
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2

    step.attempt_count = 1
    call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id=step.tool_id,
        action=step.action,
        params=copy.deepcopy(step.params),
        status=step.status,
        output=copy.deepcopy(step.output),
        metadata={"attempt_count": 1},
    )
    run.tool_calls.append(call)
    context = run.metadata.get("runtime_context") or {}
    freeze_verification_contract(
        run,
        step,
        call,
        ToolActionSpecV2(
            tool_id=step.tool_id,
            action=step.action,
            read_only=False,
            output_schema={"type": "object", "required": ["success"]},
        ),
        context,
    )
    bind_execution_receipt(call)
    verify_step_result(run=run, step=step, call=call, context=context)
    return call


def _verified_compensation(run, tool_id, action, params):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    concrete = {key: value for key, value in params.items() if key != "_runtime_context"}
    identity = canonical_hash(
        {"run_id": run.run_id, "tool_id": tool_id, "action": action, "params": concrete}
    )
    step = AgentStep(
        node_id=f"compensation_{identity}",
        step_id=f"step_compensation_{identity}",
        tool_id=tool_id,
        action=action,
        params=concrete,
        status="completed",
        output={"success": True},
    )
    run.steps.append(step)
    _seal_receipt(run, step)
    return {"success": True, "compensation_step_id": step.step_id}


def _plan(metadata: dict | None = None) -> PlanGraph:
    return PlanGraph(plan_id="p1", intent="demo", metadata=dict(metadata or {}))


def test_enabled_by_default(monkeypatch) -> None:
    monkeypatch.delenv("XCAGI_COMPENSATION", raising=False)
    assert compensation_enabled(_plan()) is True
    assert compensation_enabled(None) is False


def test_server_switch_disables(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_COMPENSATION", "0")
    assert compensation_enabled(_plan()) is False


def test_plan_metadata_can_opt_out() -> None:
    assert compensation_enabled(_plan({"compensation": False})) is False


def test_server_switch_off_skips_execution(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_COMPENSATION", "off")
    run = _run(AgentStep(node_id="n1", tool_id="products", action="create", status="completed"))
    calls: list[tuple] = []

    executed = run_compensations(
        run,
        plan=_plan(),
        execute=lambda *args: calls.append(args) or {"success": True},
        runtime_context={},
    )

    assert executed == []
    assert calls == []


def test_runs_declared_compensations_in_reverse_order(monkeypatch) -> None:
    monkeypatch.delenv("XCAGI_COMPENSATION", raising=False)
    specs = {
        ("products", "create"): {
            "compensate": {"tool_id": "products", "action": "delete", "params_from": {"id": "id"}}
        },
        ("customers", "update"): {
            "compensate": {"tool_id": "customers", "action": "restore", "params": {}}
        },
    }

    class Guard:
        def get_action_spec(self, tool_id, action):
            return specs.get((tool_id, action))

    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda tool_id, action: (Guard().get_action_spec(tool_id, action) or {}).get("compensate"),
    )
    run = _run(
        AgentStep(
            node_id="n1",
            tool_id="products",
            action="create",
            params={"id": 11},
            idempotent=False,
            status="completed",
        ),
        AgentStep(
            node_id="n2",
            tool_id="customers",
            action="update",
            params={"id": 22},
            idempotent=False,
            status="completed",
        ),
        AgentStep(
            node_id="n3",
            tool_id="reports",
            action="export",
            idempotent=True,
            status="completed",
        ),
    )
    calls: list[tuple] = []

    executed = run_compensations(
        run,
        plan=_plan(),
        execute=lambda tool_id, action, params: (
            calls.append((tool_id, action, params))
            or _verified_compensation(run, tool_id, action, params)
        ),
        runtime_context={"tenant_id": "2"},
    )

    assert [item["node_id"] for item in executed] == ["n2", "n1"]
    assert [(call[0], call[1]) for call in calls] == [
        ("customers", "restore"),
        ("products", "delete"),
    ]
    assert calls[1][2]["id"] == 11
    assert calls[1][2]["_runtime_context"] == {"tenant_id": "2"}
    assert run.metadata["compensated_node_ids"] == ["n2", "n1"]


def test_output_params_prefer_first_non_empty_path(monkeypatch) -> None:
    monkeypatch.delenv("XCAGI_COMPENSATION", raising=False)

    class Guard:
        def get_action_spec(self, tool_id, action):
            return {
                "compensate": {
                    "tool_id": tool_id,
                    "action": "delete",
                    "params_from_output": {"id": ["id", "data.id"]},
                }
            }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda tool_id, action: (Guard().get_action_spec(tool_id, action) or {}).get("compensate"),
    )
    run = _run(
        AgentStep(
            node_id="n1",
            tool_id="customers",
            action="create",
            status="completed",
            output={"success": True, "data": {"id": 31}},
        )
    )
    calls: list[tuple] = []

    run_compensations(
        run,
        plan=_plan(),
        execute=lambda tool_id, action, params: (
            calls.append((tool_id, action, params))
            or _verified_compensation(run, tool_id, action, params)
        ),
        runtime_context={},
    )

    assert calls == [("customers", "delete", {"id": 31, "_runtime_context": {}})]


def test_missing_output_id_keeps_declared_params(monkeypatch) -> None:
    monkeypatch.delenv("XCAGI_COMPENSATION", raising=False)

    class Guard:
        def get_action_spec(self, tool_id, action):
            return {
                "compensate": {
                    "tool_id": tool_id,
                    "action": "delete",
                    "params": {"force": False},
                    "params_from_output": {"id": ["data.id"]},
                }
            }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda tool_id, action: (Guard().get_action_spec(tool_id, action) or {}).get("compensate"),
    )
    run = _run(AgentStep(node_id="n1", tool_id="products", action="create", status="completed"))
    calls: list[tuple] = []

    run_compensations(
        run,
        plan=_plan(),
        execute=lambda tool_id, action, params: (
            calls.append((tool_id, action, params))
            or _verified_compensation(run, tool_id, action, params)
        ),
        runtime_context={},
    )

    assert calls == [("products", "delete", {"force": False, "_runtime_context": {}})]


def test_compensation_failure_is_recorded_without_raising(monkeypatch) -> None:
    monkeypatch.delenv("XCAGI_COMPENSATION", raising=False)

    class Guard:
        def get_action_spec(self, tool_id, action):
            return {"compensate": {"tool_id": tool_id, "action": "undo"}}

    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda tool_id, action: (Guard().get_action_spec(tool_id, action) or {}).get("compensate"),
    )
    run = _run(AgentStep(node_id="n1", tool_id="products", action="create", status="completed"))

    def broken(tool_id, action, params):
        raise OSError("database unavailable")

    executed = run_compensations(run, plan=_plan(), execute=broken, runtime_context={})

    assert executed[0]["success"] is False
    assert executed[0]["error_code"] == "compensation_execution_failed"
    assert executed[0]["recovery_action"] == "reconcile"
    assert run.metadata["compensated_node_ids"] == []


def test_compensations_are_not_repeated(monkeypatch) -> None:
    monkeypatch.delenv("XCAGI_COMPENSATION", raising=False)

    class Guard:
        def get_action_spec(self, tool_id, action):
            return {"compensate": {"tool_id": tool_id, "action": "undo"}}

    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda tool_id, action: (Guard().get_action_spec(tool_id, action) or {}).get("compensate"),
    )
    run = _run(AgentStep(node_id="n1", tool_id="products", action="create", status="completed"))
    calls: list[tuple] = []
    execute = lambda tool_id, action, params: (
        calls.append((tool_id, action)) or _verified_compensation(run, tool_id, action, params)
    )

    run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    run_compensations(run, plan=_plan(), execute=execute, runtime_context={})

    assert len(calls) == 1


def test_registry_declares_create_compensation() -> None:
    from app.domain.autonomy.autonomy_guard import get_autonomy_guard

    for tool_id in ("customers", "products", "materials"):
        spec = get_autonomy_guard().get_action_spec(tool_id, "create") or {}
        compensate = spec.get("compensate") or {}
        assert compensate.get("tool_id") == tool_id
        assert compensate.get("action") == "delete"
        assert compensate.get("params_from_output", {}).get("id")


def _orchestrator_for_compensation():
    from types import SimpleNamespace

    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator

    service = AgentOrchestrator.__new__(AgentOrchestrator)
    service._repo = SimpleNamespace(save=lambda run: None)
    return service


def test_compensating_delete_rechecks_real_action_allowlist():
    service = _orchestrator_for_compensation()
    result = execute_authorized_compensation(
        service,
        _run(),
        "products",
        "delete",
        {"id": 7, "_runtime_context": {"employee_tool_allowlist": ["products"]}},
        runtime_context={"employee_tool_allowlist": ["products.create"]},
    )
    assert result["success"] is False
    assert result["error_code"] == "tool_permission_denied"
    assert result["reason"] == "employee_tool_not_granted"


def test_original_create_approval_cannot_approve_compensating_delete():
    service = _orchestrator_for_compensation()
    run = _run(metadata={"approval_receipt": {"status": "approved"}})
    result = execute_authorized_compensation(
        service,
        run,
        "products",
        "delete",
        {"id": 7},
        runtime_context={"employee_tool_allowlist": ["products"], "approved": True},
    )
    assert result["success"] is False
    assert result["error_code"] == "compensation_approval_required"
    assert result["reconciliation_required"] is False
    assert result["outcome"] == "not_started"
    assert run.steps == []


def test_safe_compensation_obeys_original_cost_budget():
    service = _orchestrator_for_compensation()
    service._step_cost_units = lambda step: 1
    run = _run(metadata={"ai_cost_budget_units": 1, "ai_cost_units_total": 1})
    result = execute_authorized_compensation(
        service,
        run,
        "products",
        "query",
        {},
        runtime_context={},
    )
    assert result == {"success": False, "error_code": "budget_exceeded", "outcome": "not_started"}
    assert run.steps == []
    assert run.metadata["ai_cost_units_total"] == 1


def test_safe_compensation_uses_normal_step_boundary_and_stable_identity():
    service = _orchestrator_for_compensation()
    service._step_cost_units = lambda step: 1
    calls = []

    def execute(run, step, *, runtime_context, node_outputs):
        calls.append((step.step_id, dict(runtime_context), dict(step.params)))
        step.output = {"success": True, "data": []}
        step.status = "completed"
        _seal_receipt(run, step)
        run.status = "running"

    service._execute_step = execute
    run = _run(metadata={"runtime_context": {"tenant_id": "owner"}})
    run.status, run.error = "failed", "original failure"
    for _ in range(2):
        result = execute_authorized_compensation(
            service,
            run,
            "products",
            "query",
            {"_runtime_context": {"tenant_id": "attacker"}},
            runtime_context={"tenant_id": "owner"},
        )
        assert result["success"] is True
    assert len(calls) == 1
    assert calls[0][1] == {"tenant_id": "owner"}
    assert calls[0][2] == {}
    assert run.status == "failed"
    assert run.error == "original failure"
    assert len(run.steps) == 1


@pytest.mark.parametrize("forged_source", [False, True])
def test_raw_or_wrong_step_success_never_proves_compensation(forged_source):
    source = AgentStep(
        node_id="source", tool_id="products", action="create", status="completed", output={"id": 7}
    )
    run = _run(source)
    calls = []

    def execute(*args):
        calls.append(args)
        return {"success": True, "compensation_step_id": source.step_id if forged_source else ""}

    for _ in range(2):
        run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    assert len(calls) == 1
    assert run.metadata["compensated_node_ids"] == []
    assert run.metadata["compensation_results"][-1]["recovery_action"] == "reconcile"
    assert run.status == "failed"


def test_not_started_approval_can_be_readmitted_without_erasing_history():
    run = _run(
        AgentStep(
            node_id="source",
            tool_id="products",
            action="create",
            status="completed",
            output={"id": 7},
        )
    )
    calls = []

    def execute(tool_id, action, params):
        calls.append(action)
        if len(calls) == 1:
            return {
                "success": False,
                "error_code": "compensation_approval_required",
                "outcome": "not_started",
                "pending_approval": True,
            }
        return _verified_compensation(run, tool_id, action, params)

    first = run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    assert first[0]["recovery_action"] == "wait_approval"
    assert run.metadata["compensated_node_ids"] == []
    run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    assert calls == ["delete", "delete"]
    assert len(run.metadata["compensation_results"]) == 2
    assert run.metadata["compensation_results"][0] == first[0]
    assert run.metadata["compensated_node_ids"] == ["source"]
    assert (run.status, run.error) == ("failed", "original failure")


def test_unknown_compensation_blocks_predecessor_and_never_exposes_exception(caplog):
    run = _run(
        *(
            AgentStep(
                node_id=f"source-{n}",
                tool_id="products",
                action="create",
                status="completed",
                output={"id": n},
            )
            for n in (7, 8)
        )
    )
    calls = []

    def execute(*args):
        calls.append(args)
        raise OSError("private-customer-secret")

    for _ in range(2):
        run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    assert len(calls) == 1
    assert calls[0][2]["id"] == 8
    assert run.metadata["compensation_results"][0]["outcome"] == "unknown"
    assert run.metadata["compensated_node_ids"] == []
    assert "private-customer-secret" not in caplog.text + str(run.to_dict())


def test_pending_approval_blocks_earlier_undo():
    run = _run(
        *(
            AgentStep(
                node_id=f"source-{n}",
                tool_id="products",
                action="create",
                status="completed",
                output={"id": n},
            )
            for n in (7, 8)
        )
    )
    calls = []

    def execute(tool_id, action, params):
        calls.append(params["id"])
        return {
            "success": False,
            "error_code": "compensation_approval_required",
            "outcome": "not_started",
            "pending_approval": True,
        }

    run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    assert calls == [8]
    assert run.metadata["compensation_results"][0]["recovery_action"] == "wait_approval"
    assert run.metadata["compensated_node_ids"] == []


def test_legacy_raw_success_without_any_verification_contract_never_completes():
    service = _orchestrator_for_compensation()
    service._step_cost_units = lambda step: 0
    calls = []

    def execute(run, step, **kwargs):
        calls.append(step.step_id)
        step.status, step.output = "completed", {"success": True}

    service._execute_step = execute
    run = _run()
    for _ in range(2):
        result = execute_authorized_compensation(
            service, run, "products", "query", {}, runtime_context={}
        )
        assert result["success"] is False
        assert result["outcome"] == "unknown"
    assert len(calls) == 1 and run.tool_calls == []


def test_unverified_original_completed_step_never_authorizes_undo():
    run = _run(
        AgentStep(
            node_id="source",
            tool_id="products",
            action="create",
            status="completed",
            output={"id": 7},
        )
    )
    run.tool_calls.clear()
    results = run_compensations(
        run,
        plan=_plan(),
        execute=lambda *args: pytest.fail("unverified original effect must not be undone"),
        runtime_context={},
    )
    assert results[0]["error_code"] == "compensation_original_unsettled"
    assert results[0]["outcome"] == "not_started"
    assert run.metadata["compensated_node_ids"] == []


def test_original_unknown_blocks_undo_but_known_failure_is_not_unknown():
    source = AgentStep(
        node_id="source", tool_id="products", action="create", status="completed", output={"id": 7}
    )
    failed = AgentStep(
        node_id="failed",
        tool_id="products",
        action="query",
        status="failed",
        output={
            "success": False,
            "error_type": "RuntimeError",
            "retryable": False,
            "outcome": "failed",
        },
    )
    run = _run(source, failed, metadata={"non_retryable": True})
    run.status = "unknown"
    calls = []

    def execute(tool_id, action, params):
        calls.append(action)
        return _verified_compensation(run, tool_id, action, params)

    first = run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    assert calls == [] and first[0]["outcome"] == "not_started"
    run.status = "failed"
    run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    assert calls == ["delete"]
    assert run.metadata["compensated_node_ids"] == ["source"]


def test_registry_failure_remains_visible_and_unstarted(monkeypatch, caplog):
    run = _run(AgentStep(node_id="source", tool_id="products", action="create", status="completed"))

    def unavailable(*args):
        raise OSError("private-registry-secret")

    monkeypatch.setattr("app.application.agent_orchestrator.compensation._spec_for", unavailable)
    results = run_compensations(
        run,
        plan=_plan(),
        execute=lambda *args: pytest.fail("must not dispatch"),
        runtime_context={},
    )
    assert results[0]["error_code"] == "compensation_contract_unavailable"
    assert results[0]["outcome"] == "not_started"
    assert "private-registry-secret" not in caplog.text + str(run.to_dict())


def test_wrong_persisted_step_binding_never_becomes_compensated():
    source = AgentStep(
        node_id="source", tool_id="products", action="create", status="completed", output={"id": 7}
    )
    run = _run(source)
    run.metadata.update(
        compensated_node_ids=["source"],
        compensation_results=[
            {
                "node_id": "source",
                "tool_id": "products",
                "action": "create",
                "success": True,
                "outcome": "completed",
                "compensation_step_id": source.step_id,
            }
        ],
    )
    run_compensations(
        run, plan=_plan(), execute=lambda *args: pytest.fail("must not replay"), runtime_context={}
    )
    assert run.metadata["compensated_node_ids"] == []
    assert run.metadata["compensation_results"][-1]["recovery_action"] == "reconcile"


@pytest.mark.parametrize("missing_source", [False, True])
def test_sql_reopen_preserves_legacy_compensation_fence(tmp_path, missing_source):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    url = f"sqlite:///{tmp_path / 'legacy-compensation.sqlite'}"
    engine = create_engine(url)
    repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    run = _run(
        AgentStep(
            node_id="source",
            tool_id="products",
            action="create",
            status="completed",
            output={"id": 7},
        )
    )
    run.metadata["compensated_node_ids"] = ["source"]
    if missing_source:
        run.steps.clear()
        run.tool_calls.clear()
    repository.save(run)
    run_compensations(
        run,
        plan=_plan(),
        execute=lambda *args: pytest.fail("a legacy compensation must not replay"),
        runtime_context={},
        persist=repository.save,
    )
    repository.save(run)
    engine.dispose()
    reopened = create_engine(url)
    try:
        repository = SQLAlchemyAgentRunRepository(
            session_factory=sessionmaker(bind=reopened), auto_create=False
        )
        restored = repository.get(run.run_id)
        assert requires_retry_reconciliation(restored) is True
    finally:
        reopened.dispose()


def test_interrupted_recheck_never_drops_other_legacy_compensations():
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation

    run = _run(
        *(
            AgentStep(
                node_id=f"source-{n}",
                tool_id="products",
                action="create",
                status="completed",
                output={"id": n},
            )
            for n in (7, 8)
        )
    )
    run.metadata["compensated_node_ids"] = ["source-7", "source-8"]
    saved = []

    def persist_then_interrupt(snapshot):
        saved.append(copy.deepcopy(snapshot))
        raise InterruptedError("stop after the first persisted recheck")

    with pytest.raises(InterruptedError):
        run_compensations(
            run,
            plan=_plan(),
            execute=lambda *args: pytest.fail("must not replay a legacy compensation"),
            runtime_context={},
            persist=persist_then_interrupt,
        )
    restored = saved[0]
    recorded = set(restored.metadata["compensated_node_ids"]) | {
        row["node_id"] for row in restored.metadata["compensation_results"]
    }
    assert recorded == {"source-7", "source-8"}
    assert requires_retry_reconciliation(restored) is True


def test_revoked_access_cannot_erase_an_already_verified_compensation():
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation

    run = _run(
        AgentStep(
            node_id="source",
            tool_id="products",
            action="create",
            status="completed",
            output={"id": 7},
        )
    )
    run_compensations(
        run,
        plan=_plan(),
        execute=lambda tool, action, params: _verified_compensation(run, tool, action, params),
        runtime_context={},
    )
    assert run.metadata["compensated_node_ids"] == ["source"]
    original = copy.deepcopy(run.metadata["compensation_results"][0])
    run_compensations(
        run,
        plan=_plan(),
        execute=lambda *args: pytest.fail("the original compensation must not replay"),
        runtime_context={"employee_tool_allowlist": ["products.query"]},
    )
    assert run.metadata["compensation_results"][0] == original
    assert requires_retry_reconciliation(run) is True


@pytest.mark.parametrize("missing_report", [False, True])
def test_sql_reopen_rechecks_original_compensation_without_replay(tmp_path, missing_report):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.result_verification import verify_step_result
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    path = f"sqlite:///{tmp_path / 'compensation.sqlite'}"
    engine = create_engine(path)
    service = _orchestrator_for_compensation()
    service._repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    service._can_auto_execute = lambda step: True  # Host policy admits this test's delete.
    service._step_cost_units = lambda step: 0
    run = _run(
        AgentStep(
            node_id="source",
            tool_id="products",
            action="create",
            status="completed",
            output={"id": 7},
        )
    )
    dispatches = []

    def execute(run, step, **kwargs):
        dispatches.append(step.step_id)
        step.status, step.output = (
            "completed",
            {"success": True, "data": {"private": "original-receipt"}},
        )
        call = _seal_receipt(run, step)
        if missing_report:
            call.metadata.pop("verification")
        else:
            call.metadata["verification"].update(status="inconclusive", accepted=False)

    service._execute_step = execute
    apply_failure_compensations(service, run, plan=_plan(), runtime_context={})
    assert run.metadata["compensated_node_ids"] == []
    assert run.metadata["compensation_results"][0]["success"] is False
    engine.dispose()
    reopened = create_engine(path)
    service._repo = SQLAlchemyAgentRunRepository(
        session_factory=sessionmaker(bind=reopened), auto_create=False
    )
    try:
        restored = service._repo.get(run.run_id)
        service._execute_step = lambda *args, **kwargs: pytest.fail(
            "original compensation must not replay"
        )
        denied = execute_authorized_compensation(
            service,
            restored,
            "products",
            "delete",
            {"id": 7},
            runtime_context={"employee_tool_allowlist": ["products.query"]},
        )
        assert denied["outcome"] == "unknown" and denied["retryable"] is False
        assert "original-receipt" not in str(denied)
        apply_failure_compensations(service, restored, plan=_plan(), runtime_context={})
        assert len(dispatches) == 1 and restored.metadata["compensated_node_ids"] == []
        comp_step = restored.steps[-1]
        call = restored.tool_calls[-1]
        raw_output = copy.deepcopy(call.output)
        verify_step_result(run=restored, step=comp_step, call=call, context={})
        service._repo.save(restored)
        restored = service._repo.get(run.run_id)
        apply_failure_compensations(service, restored, plan=_plan(), runtime_context={})
        assert len(dispatches) == 1
        assert restored.metadata["compensated_node_ids"] == ["source"]
        assert len(restored.metadata["compensation_results"]) == 2
        assert (restored.status, restored.error) == ("failed", "original failure")
        assert restored.tool_calls[-1].output == raw_output
        denied = execute_authorized_compensation(
            service,
            restored,
            "products",
            "delete",
            {"id": 7},
            runtime_context={"employee_tool_allowlist": ["products.query"]},
        )
        assert denied["success"] is False and denied["error_code"] == "tool_permission_denied"
        assert denied["outcome"] != "not_started"
        assert "original-receipt" not in str(denied)
        assert len(dispatches) == 1
    finally:
        reopened.dispose()
