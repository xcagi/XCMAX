"""失败补偿：受信补偿声明、逆序执行、输出取值与服务端开关。"""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.compensation import (
    apply_failure_compensations,
    compensation_enabled,
    execute_authorized_compensation,
    run_compensations,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_repair import RunRepair
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, get_tool_action_spec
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


def _seal_receipt(run, step, *, spec=None):
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )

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
        spec or ToolActionSpecV2(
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
        execute=lambda tool_id, action, params, source_step_id: (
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
        execute=lambda tool_id, action, params, source_step_id: (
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
        execute=lambda tool_id, action, params, source_step_id: (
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

    def broken(tool_id, action, params, source_step_id):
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
    execute = lambda tool_id, action, params, source_step_id: (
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
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    service = AgentOrchestrator.__new__(AgentOrchestrator)
    service._repo = InMemoryAgentRunRepository()
    return service


def test_compensating_delete_rechecks_real_action_allowlist():
    service = _orchestrator_for_compensation()
    run = service._repo.save(_run())
    result = execute_authorized_compensation(
        service,
        run,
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
    service._repo.save(run)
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
    service._repo.save(run)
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


@pytest.mark.parametrize("independently_verified", [False, True])
def test_safe_compensation_uses_normal_step_boundary_and_stable_identity(independently_verified):
    service = _orchestrator_for_compensation()
    service._step_cost_units = lambda step: 1
    calls = []

    def execute(run, step, *, runtime_context, node_outputs):
        calls.append((step.step_id, dict(runtime_context), dict(step.params)))
        step.output = {"success": True, "data": []}
        step.status = "completed"
        if independently_verified:
            _seal_receipt(run, step)
        run.status = "running"

    service._execute_step = execute
    run = _run(metadata={"runtime_context": {"tenant_id": "owner"}})
    run.status, run.error = "failed", "original failure"
    service._repo.save(run)
    for _ in range(2):
        result = execute_authorized_compensation(
            service,
            run,
            "products",
            "query",
            {"_runtime_context": {"tenant_id": "attacker"}},
            runtime_context={"tenant_id": "owner"},
        )
        assert result["success"] is independently_verified
        if not independently_verified:
            assert result["error_code"] == "compensation_verification_required"
    assert len(calls) == 1
    assert calls[0][1] == {
        "tenant_id": "owner",
        "tool_schema_digest": get_tool_action_spec("products", "query").schema_digest,
    }
    assert calls[0][2] == {}
    assert run.status == "failed"
    assert run.error == "original failure"
    assert len(run.steps) == 1


def test_compensation_reconciliation_cannot_dispatch_without_original_receipt():
    service = _orchestrator_for_compensation()
    run = _run()
    service._repo.save(run)
    service._execute_step = lambda *args, **kwargs: pytest.fail("reconciliation cannot dispatch")

    result = execute_authorized_compensation(
        service, run, "products", "query", {}, runtime_context={}, reconcile_only=True
    )

    assert result["error_code"] == "compensation_original_receipt_missing"
    assert result["reconciliation_required"] is True
    assert service._repo.get(run.run_id).steps == []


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

    def execute(tool_id, action, params, source_step_id):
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

    def execute(tool_id, action, params, source_step_id):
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
    service._repo.save(run)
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

    def execute(tool_id, action, params, source_step_id):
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
        execute=lambda tool, action, params, source_step_id: _verified_compensation(
            run, tool, action, params
        ),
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
def test_sql_reopen_rechecks_original_compensation_without_replay(
    tmp_path, monkeypatch, missing_report
):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    path = f"sqlite:///{tmp_path / 'compensation.sqlite'}"
    engine = create_engine(path)
    service = _orchestrator_for_compensation()
    service._repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    monkeypatch.setattr(
        RunRepair, "can_auto_execute", lambda step, context: step.action == "delete"
    )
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
    service._repo.save(run)
    dispatches = []
    readback_status = ["inconclusive"]
    observed = []

    def readback(**kwargs):
        observed.append(kwargs["call"].call_id)
        status = readback_status[0]
        return {
            "status": status,
            "code": "original_undo_readback",
            "checks": [
                {
                    "check_id": "original_effect_removed",
                    "status": "passed" if status == "verified" else "unavailable",
                    "source": "separate_test_store",
                    "evidence": {"removed_id": 7},
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        readback,
    )

    def execute(run, step, **kwargs):
        dispatches.append(step.step_id)
        step.status, step.output = (
            "completed",
            {"success": True, "data": {"private": "original-receipt"}},
        )
        call = _seal_receipt(run, step, spec=get_tool_action_spec(step.tool_id, step.action))
        if missing_report:
            call.metadata.pop("verification")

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
        assert "verification" not in denied
        apply_failure_compensations(service, restored, plan=_plan(), runtime_context={})
        assert len(dispatches) == 1 and restored.metadata["compensated_node_ids"] == []
        call = restored.tool_calls[-1]
        original_call_id = call.call_id
        raw_output = copy.deepcopy(call.output)
        blocked_history = copy.deepcopy(restored.metadata["compensation_results"])
        assert len(blocked_history) == 2
        assert all(row["outcome_unknown"] for row in blocked_history)
        readback_status[0] = "verified"
        restored = service._repo.get(run.run_id)
        apply_failure_compensations(service, restored, plan=_plan(), runtime_context={})
        assert len(dispatches) == 1
        assert restored.metadata["compensated_node_ids"] == ["source"]
        assert restored.metadata["compensation_results"][:-1] == blocked_history
        assert restored.metadata["compensation_results"][-1]["success"] is True
        assert (restored.status, restored.error) == ("failed", "original failure")
        assert restored.tool_calls[-1].call_id == original_call_id
        assert restored.tool_calls[-1].output == raw_output
        assert observed == [original_call_id] * 3
        completed_history = copy.deepcopy(restored.metadata["compensation_results"])
        completed_report = copy.deepcopy(restored.tool_calls[-1].metadata["verification"])
        apply_failure_compensations(service, restored, plan=_plan(), runtime_context={})
        assert restored.metadata["compensation_results"] == completed_history
        assert restored.tool_calls[-1].metadata["verification"] == completed_report
        assert observed == [original_call_id] * 3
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


@pytest.mark.parametrize("readback_status", ["inconclusive", "failed", "verified"])
@pytest.mark.parametrize("persisted_status", [None, "running", "failed"])
def test_compensation_success_requires_original_independent_readback(
    tmp_path, monkeypatch, readback_status, persisted_status
):
    """A committed undo is not verified merely because the executor returned True."""
    import sqlite3

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_usage import RunUsageLedger
    from app.application.agent_orchestrator.step_execution import StepExecution
    from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, ToolValidationResult
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
    from app.db.db_base import Base

    path = tmp_path / "compensation.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE original_effects(id INTEGER PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO original_effects(id) VALUES (7)")
    service = _orchestrator_for_compensation()
    service._repo = repository
    monkeypatch.setattr(
        RunRepair, "can_auto_execute", lambda step, context: step.action == "delete"
    )
    service._step_cost_units = lambda step: 0
    spec = ToolActionSpecV2(
        tool_id="products",
        action="delete",
        risk="low",
        idempotent=False,
        output_schema={
            "type": "object",
            "required": ["success", "id"],
            "properties": {"success": {"type": "boolean"}, "id": {"type": "integer"}},
        },
    )
    validation = ToolValidationResult(ok=True, tool_id=spec.tool_id, action=spec.action, spec=spec)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_spec.validate_tool_call", lambda *a: validation
    )
    context = {"tenant_id": "7", "user_id": "7", "actor_id": "7"}
    run = _run(metadata={"runtime_context": copy.deepcopy(context)})
    if persisted_status is not None:
        run.status = persisted_status
        run.error = "original failure" if persisted_status == "failed" else ""
        repository.save(run)
    run.status, run.error = "failed", "original failure"
    dispatched, observed, parent_checkpoints = [], [], []
    receipt = {"success": True, "id": 7}
    current_status = [readback_status]
    save, save_if_unchanged = repository.save, repository.save_if_unchanged

    def record_parent_checkpoint(candidate):
        saved = save(candidate)
        parent_checkpoints.append((saved.status, saved.error))
        return saved

    monkeypatch.setattr(repository, "save", record_parent_checkpoint)

    def record_parent_cas(candidate, previous):
        accepted = save_if_unchanged(candidate, previous)
        if accepted:
            saved = repository.get(candidate.run_id)
            parent_checkpoints.append((saved.status, saved.error))
        return accepted

    monkeypatch.setattr(repository, "save_if_unchanged", record_parent_cas)

    def execute(*args, **kwargs):
        parent = repository.get(run.run_id)
        assert (parent.status, parent.error) == ("failed", "original failure")
        dispatched.append(1)
        with sqlite3.connect(path) as business:
            business.execute("DELETE FROM original_effects WHERE id=7")
        return copy.deepcopy(receipt)

    def verify(**kwargs):
        with sqlite3.connect(path) as independent:
            assert independent.execute("SELECT id FROM original_effects LIMIT 1").fetchall() == []
        observed.append(kwargs["call"].call_id)
        status = current_status[0]
        return {
            "status": status,
            "code": "original_undo_readback",
            "checks": [
                {
                    "check_id": "original_effect_removed",
                    "source": "separate_sql_connection",
                    "status": {
                        "verified": "passed",
                        "failed": "failed",
                        "inconclusive": "unavailable",
                    }[status],
                    "evidence": {"removed_id": 7},
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result", verify
    )
    dependencies = SimpleNamespace(
        action_spec=lambda *a: spec, validate=lambda *a: validation, refresh_budget=lambda run: None
    )
    executor = StepExecution(
        repository,
        SimpleNamespace(execute_with_deadline=execute),
        RunUsageLedger(dependencies),
        dependencies,
        attach_artifacts=lambda *a, **kw: None,
        observe=lambda *a, **kw: {},
    )
    service._execute_step = executor.execute_step
    try:
        if persisted_status is None:
            with pytest.raises(WorkerLeaseLost, match="original task missing"):
                execute_authorized_compensation(
                    service, run, "products", "delete", {"id": 7}, runtime_context=context
                )
            assert dispatched == observed == parent_checkpoints == []
            assert run.steps == run.tool_calls == []
            assert repository.get(run.run_id) is None
            with sqlite3.connect(path) as independent:
                assert independent.execute("SELECT id FROM original_effects").fetchall() == [(7,)]
            return
        result = execute_authorized_compensation(
            service, run, "products", "delete", {"id": 7}, runtime_context=context
        )
        assert result["success"] is (readback_status == "verified")
        assert (run.status, run.error) == ("failed", "original failure")
        assert run.steps[0].output == receipt  # Original execution fact stays unchanged.
        first_call_id = run.tool_calls[0].call_id
        assert dispatched == [1]
        reopened = repository.get(run.run_id)
        assert reopened is not None
        current_status[0] = "verified"
        # A prior write's readback must remain possible after the execution budget is spent.
        reopened.metadata.update(ai_cost_budget_units=1, ai_cost_units_total=1)
        service._step_cost_units = lambda step: 1
        result = execute_authorized_compensation(
            service, reopened, "products", "delete", {"id": 7}, runtime_context=context
        )
        assert result["success"] is True
        assert dispatched == [1]
        assert observed[-1] == first_call_id
        assert reopened.tool_calls[0].call_id == first_call_id
        assert reopened.tool_calls[0].output == receipt
        recovered = repository.get(run.run_id)
        assert (
            recovered.tool_calls[0].metadata["verification"]
            == reopened.tool_calls[0].metadata["verification"]
        )
        assert recovered.tool_calls[0].metadata["verification"]["status"] == "verified"
        assert reopened.metadata["ai_cost_units_total"] == 1
        assert (reopened.status, reopened.error) == ("failed", "original failure")
        assert parent_checkpoints
        assert set(parent_checkpoints) == {("failed", "original failure")}
    finally:
        engine.dispose()


@pytest.mark.parametrize("authoritative_status", ["cancelled", "failed"])
def test_compensation_cannot_dispatch_after_authoritative_parent_changed(authoritative_status):
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    service = _orchestrator_for_compensation()
    service._repo = InMemoryAgentRunRepository()
    current = _run()
    current.status, current.error = authoritative_status, "authoritative reason"
    service._repo.save(current)
    stale = copy.deepcopy(current)
    stale.status, stale.error = "failed", "stale failure"
    service._execute_step = lambda *a, **kw: pytest.fail("changed parent cannot authorize undo")
    with pytest.raises(WorkerLeaseLost, match="original task changed"):
        execute_authorized_compensation(service, stale, "products", "query", {}, runtime_context={})
    saved = service._repo.get(current.run_id)
    assert (saved.status, saved.error) == (authoritative_status, "authoritative reason")
    assert (stale.status, stale.error) == (saved.status, saved.error)
    assert saved.steps == saved.tool_calls == []


@pytest.mark.parametrize(
    "status",
    ["succeeded", "completed", "cancelled", "rejected", "unknown", "blocked", "waiting_approval"],
)
def test_nonfailed_parent_cannot_authorize_new_compensation(status):
    service = _orchestrator_for_compensation()
    run = _run()
    run.status = status
    service._repo.save(run)
    before = service._repo.get(run.run_id).to_dict()
    service._execute_step = lambda *a, **kw: pytest.fail("nonfailed parent cannot dispatch undo")
    result = execute_authorized_compensation(
        service, run, "products", "query", {}, runtime_context={}
    )
    assert result["success"] is False
    assert result["error_code"] == "compensation_parent_not_failed"
    assert result["execution"] == {"outcome": "not_executed", "committed": False}
    assert service._repo.get(run.run_id).to_dict() == before
    assert run.steps == run.tool_calls == []


@pytest.mark.parametrize("loss", ["missing", "cas", "dispatch"])
def test_failure_compensation_never_saves_after_losing_original_parent(monkeypatch, loss):
    from app.application.agent_orchestrator.compensation import apply_failure_compensations
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda *a: {"tool_id": "products", "action": "query"},
    )
    service = _orchestrator_for_compensation()
    run = _run(
        AgentStep(
            node_id="original",
            tool_id="products",
            action="create",
            status="completed",
            idempotent=False,
        )
    )
    run.error = "original failure"
    original_calls = copy.deepcopy(run.tool_calls)
    if loss != "missing":
        service._repo.save(run)
    save, cas = service._repo.save, service._repo.save_if_unchanged
    writes, dispatches = [], []

    def record_save(candidate):
        writes.append(candidate.error)
        return save(candidate)

    def competing_failure(candidate, previous):
        current = service._repo.get(run.run_id)
        current.error = "new authoritative failure"
        save(current)
        return cas(candidate, previous)

    def lost_dispatch(*a, **kw):
        dispatches.append(True)
        raise WorkerLeaseLost("worker lease lost before tool dispatch")

    monkeypatch.setattr(service._repo, "save", record_save)
    if loss == "cas":
        monkeypatch.setattr(service._repo, "save_if_unchanged", competing_failure)
    service._step_cost_units = lambda step: 0
    service._execute_step = lost_dispatch
    with pytest.raises(WorkerLeaseLost):
        apply_failure_compensations(service, run, plan=_plan(), runtime_context={})
    assert writes == (["original failure"] if loss == "dispatch" else [])
    assert dispatches == ([True] if loss == "dispatch" else [])
    saved = service._repo.get(run.run_id)
    if loss == "missing":
        assert saved is None
    else:
        assert (saved.status, saved.error) == (
            "failed",
            "new authoritative failure" if loss == "cas" else "original failure",
        )
        assert len(saved.steps) == (2 if loss == "dispatch" else 1)
        assert saved.tool_calls == original_calls


def test_failed_attempt_is_not_compensated_and_prior_results_are_preserved(monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda *a: {"tool_id": "products", "action": "delete"},
    )
    run = _run(
        AgentStep(node_id="n2", tool_id="products", action="create", status="completed"),
        metadata={
            "compensated_node_ids": ["n1"],
            "compensation_results": [{"node_id": "n1", "success": True}],
        },
    )
    result = run_compensations(
        run,
        plan=_plan(),
        execute=lambda *a: {
            "success": False,
            "outcome": "unknown",
            "reconciliation_required": True,
            "error_code": "original_receipt_missing",
        },
        runtime_context={},
    )
    assert result[0]["success"] is False
    assert run.metadata["compensated_node_ids"] == ["n1"]
    assert [r["node_id"] for r in run.metadata["compensation_results"]] == ["n1", "n2"]


def test_pending_success_flag_does_not_claim_compensation(monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for", lambda *a: {"action": "delete"}
    )
    run = _run(AgentStep(node_id="n1", tool_id="products", action="create", status="completed"))
    result = run_compensations(
        run,
        plan=_plan(),
        execute=lambda *a: {"success": True, "execution_state": "queued"},
        runtime_context={},
    )
    assert result[0]["success"] is False
    assert run.metadata["compensated_node_ids"] == []


@pytest.mark.parametrize("unknown", ["exception", "missing", "pending"])
def test_unidentified_compensation_outcome_never_replays(monkeypatch, unknown):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for", lambda *a: {"action": "delete"}
    )
    run = _run(AgentStep(node_id="n1", tool_id="products", action="create", status="completed"))
    calls = []

    def execute(*args):
        calls.append(1)
        if unknown == "exception":
            raise OSError("connection lost after commit")
        return {
            "success": False,
            "execution_state": "queued" if unknown == "pending" else "unknown",
        }

    run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    run_compensations(run, plan=_plan(), execute=execute, runtime_context={})
    assert calls == [1]
    assert run.metadata["compensated_node_ids"] == []
    assert len(run.metadata["compensation_results"]) == 1


@pytest.mark.parametrize("independently_verified", [False, True])
def test_compensation_identity_is_per_original_step_and_never_undoes_its_own_steps(
    monkeypatch, independently_verified
):
    from app.application.agent_orchestrator.compensation import apply_failure_compensations

    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for", lambda *a: {"action": "query"}
    )
    service = _orchestrator_for_compensation()
    service._step_cost_units = lambda step: 0
    calls = []

    def execute(run, step, **kwargs):
        calls.append(step.step_id)
        step.output, step.status = {"success": True, "data": []}, "completed"
        if independently_verified:
            _seal_receipt(run, step)

    service._execute_step = execute
    run = _run(
        *(
            AgentStep(node_id=node, tool_id="products", action="create", status="completed")
            for node in ("n1", "n2")
        )
    )
    run.status, run.error = "failed", "original failure"
    service._repo.save(run)
    for _ in range(2):
        apply_failure_compensations(service, run, plan=_plan(), runtime_context={})
    expected_dispatches = 2 if independently_verified else 1
    assert len(calls) == len(set(calls)) == expected_dispatches
    assert len(run.steps) == 2 + expected_dispatches
    assert [step.depends_on for step in run.steps[2:]] == [
        [step.step_id] for step in reversed(run.steps[:2])
    ][:expected_dispatches]
    assert run.metadata["compensated_node_ids"] == (["n2", "n1"] if independently_verified else [])
    assert [r["node_id"] for r in run.metadata["compensation_results"]] == ["n2", "n1"]
    if not independently_verified:
        assert run.metadata["compensation_results"][0]["outcome_unknown"] is True
        assert run.metadata["compensation_results"][1]["outcome"] == "not_started"
    assert (run.status, run.error) == ("failed", "original failure")


def test_legacy_compensation_identity_is_not_replayed_when_source_binding_is_added():
    service = _orchestrator_for_compensation()
    service._step_cost_units = lambda step: 0
    calls = []

    def execute(run, step, **kwargs):
        calls.append(step.step_id)
        step.output, step.status = {"success": True}, "completed"

    service._execute_step = execute
    run = _run()
    service._repo.save(run)
    execute_authorized_compensation(service, run, "products", "query", {}, runtime_context={})
    result = execute_authorized_compensation(
        service, run, "products", "query", {}, runtime_context={}, source_step_id="original-step"
    )
    assert calls == [run.steps[0].step_id]
    assert result["success"] is False
    assert result["error_code"] == "compensation_verification_required"
    assert len(run.steps) == 1


@pytest.fixture
def changing_compensation_registry(monkeypatch):
    from app.application.agent_orchestrator.compensation import apply_failure_compensations
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    version, permission, calls = [1], [True], []
    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda *a: {"tool_id": "products", "action": "undo", "params": {"id": version[0]}},
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_spec.validate_tool_call",
        lambda tool, action, params: SimpleNamespace(
            ok=True, spec=ToolActionSpecV2(
                tool_id=tool, action=action, risk="low", idempotent=False
            )
        ),
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial", lambda *a: None
    )

    def execute(run, step, **kwargs):
        calls.append(dict(step.params))
        step.output = {"success": False, "outcome": "unknown", "reconciliation_required": True}
        step.status = "failed"

    monkeypatch.setattr(RunRepair, "can_auto_execute", lambda step, context: permission[0])
    service = SimpleNamespace(
        _repo=InMemoryAgentRunRepository(),
        _step_cost_units=lambda step: 0,
        _execute_step=execute,
    )
    run = _run(
        AgentStep(
            node_id="original",
            tool_id="products",
            action="create",
            status="completed",
            idempotent=False,
        )
    )
    run.status = "failed"
    service._repo.save(run)

    def invoke():
        apply_failure_compensations(service, run, plan=_plan(), runtime_context={})

    return version, permission, calls, run, invoke


@pytest.mark.parametrize("history_saved", [True, False])
def test_unknown_original_compensation_cannot_create_another_after_registry_changes(
    changing_compensation_registry, history_saved
):
    version, permission, calls, run, invoke = changing_compensation_registry
    invoke()
    assert calls == [{"id": 1}]
    assert run.metadata["compensation_results"][0]["outcome_unknown"] is True
    if not history_saved:
        run.metadata.pop("compensation_results")  # Crash after the original step receipt was saved.
    version[0] = 2
    invoke()
    assert calls == [{"id": 1}]
    assert run.metadata["compensation_results"][-1]["compensation_step_id"] == run.steps[1].step_id


def test_proven_unstarted_approval_block_can_recheck_after_authorization(
    changing_compensation_registry,
):
    version, permission, calls, run, invoke = changing_compensation_registry
    permission[0] = False
    invoke()
    assert calls == []
    assert run.metadata["compensation_results"][0]["error_code"] == "compensation_approval_required"
    assert run.metadata["compensation_results"][0]["outcome_unknown"] is False
    permission[0] = True
    invoke()
    assert calls == [{"id": 1}]
