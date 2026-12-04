from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator import AgentOrchestrator, set_agent_run_repository_for_tests
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_repository import (
    SQLAlchemyTaskExecutionRepository,
    set_task_execution_repository_for_tests,
)
from app.fastapi_routes.domains.agent.agent_routes import router
from app.infrastructure.auth.agent_principal import require_agent_principal
from app.infrastructure.xiaox.binding import (
    XiaoxBindingError,
    XiaoxBindingStore,
    prepare_xiaox_resume,
)
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import freeze_inventory

_PRIVATE_CONTROL_MARKERS = (
    "/srv/private/xiaox/control.json",
    "control-token-canary",
    "control-stack-canary",
)


@pytest.fixture
def control_setup(trusted_actor, monkeypatch, request):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["customer.edit", "product.view"])
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    set_agent_run_repository_for_tests(repository)
    set_task_execution_repository_for_tests(
        SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    )
    original_goal = getattr(request, "param", {"message": "创建客户fixture", "kind": "write"})
    run = AgentRun(
        user_id=str(actor.user_id),
        message=original_goal["message"],
        status="running",
        intent="xiaox.runtime",
    )
    run.metadata.update(
        runtime_context=actor.context,
        _xiaox_system_prompt="server instructions",
        _xiaox_input_data={"source": "original"},
        runtime_completion_mode="auto",
        runtime_allowed_actions=None,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract

    contract = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    repository.save(run)
    store = XiaoxBindingStore(repository)
    grant = store.create(run.run_id)
    store.update(
        run.run_id,
        lambda current, _metadata: freeze_inventory(
            current, [{"source": current.message, "kind": original_goal["kind"]}]
        ),
    )
    orchestrator = AgentOrchestrator(repository=repository)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_agent_principal] = lambda: actor.principal
    with TestClient(app) as client:
        yield SimpleNamespace(
            actor=actor,
            store=store,
            run=run,
            grant=grant,
            orchestrator=orchestrator,
            app=app,
            client=client,
        )
    set_agent_run_repository_for_tests(None)
    set_task_execution_repository_for_tests(None)


def test_public_run_does_not_leak_callback_hashes_or_actor_proofs(control_setup):
    setup = control_setup
    response = setup.client.get(f"/api/agent/runs/{setup.run.run_id}")
    assert response.status_code == 200
    for value in (
        "token_hashes",
        "_actor_authorization",
        "_xiaox_system_prompt",
        "server instructions",
        setup.actor.context["_actor_authorization"]["proof"],
    ):
        assert value not in response.text
    assert setup.store.authenticate(setup.grant.mcp_token).run_id == setup.run.run_id
    assert (
        setup.store.get(setup.run.run_id).run.metadata["_xiaox_system_prompt"]
        == "server instructions"
    )


def test_cancel_revokes_root_and_cancels_pending_child(control_setup):
    setup = control_setup
    bridge = XiaoxToolBridge(setup.store, setup.orchestrator)
    receipt = bridge.invoke(
        setup.grant.mcp_token,
        "execute_action",
        {
            "schema_digest": bridge.invoke(
                setup.grant.mcp_token,
                "capability_describe",
                {"tool_id": "customers", "action": "create"},
            )["capability"]["schema_digest"],
            "call_id": "write",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    response = setup.client.post(f"/api/agent/runs/{setup.run.run_id}/cancel")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "cancelled"
    assert setup.store.repository.get(receipt["run_id"]).status == "cancelled"
    with pytest.raises(XiaoxBindingError):
        setup.store.authenticate(setup.grant.mcp_token)


@pytest.mark.parametrize(
    "control_setup", [{"message": "解释原任务状态", "kind": "reply"}], indirect=True
)
def test_pause_resume_uses_saved_instructions_and_original_xiaox_run(control_setup, monkeypatch):
    setup = control_setup
    seen = []

    def runtime(**kwargs):
        seen.append(kwargs)
        assert setup.store.repository.get(setup.run.run_id).status == "queued"
        setup.store.update(
            setup.run.run_id, lambda run, metadata: setattr(run, "status", "running")
        )
        setup.store.update(
            setup.run.run_id, lambda run, metadata: setattr(run, "status", "completed")
        )
        return {"ok": True, "runtime": "xiaox", "execution_state": "completed"}

    monkeypatch.setattr("app.application.agent_runtime.gateway.run_runtime_task", runtime)
    monkeypatch.setattr(
        AgentOrchestrator, "stage_resume_run", lambda *a, **k: pytest.fail("native parent resume")
    )
    assert setup.client.post(f"/api/agent/runs/{setup.run.run_id}/pause").status_code == 200
    response = setup.client.post(
        f"/api/agent/runs/{setup.run.run_id}/resume",
        json={
            "request_id": "resume-one",
            "message": "补充原任务信息",
            "system_prompt": "untrusted",
        },
    )
    assert response.status_code == 200, response.text
    assert len(seen) == 1
    assert seen[0]["run_id"] == setup.run.run_id
    assert seen[0]["system_prompt"] == "server instructions"
    assert seen[0]["input_data"] == {"source": "original"}
    assert seen[0]["runtime_context"]["turn_id"] == "resume-one"
    assert (
        seen[0]["runtime_context"]["_actor_authorization"]
        == setup.actor.context["_actor_authorization"]
    )
    assert setup.store.repository.latest_task_control(setup.run.run_id).action == "resume"


def test_retry_is_dispatched_to_xiaox_without_native_plan_replay(control_setup, monkeypatch):
    setup = control_setup
    setup.store.close(setup.run.run_id, "failed")
    setup.store.update(setup.run.run_id, lambda run, metadata: setattr(run, "status", "failed"))
    seen = []
    monkeypatch.setattr(
        "app.application.agent_runtime.gateway.run_runtime_task",
        lambda **kwargs: (
            seen.append(kwargs)
            or {
                "ok": True,
                "runtime": "xiaox",
                "execution_state": "completed",
            }
        ),
    )
    monkeypatch.setattr(
        AgentOrchestrator, "retry_run", lambda *a, **k: pytest.fail("native parent retry")
    )
    response = setup.client.post(f"/api/agent/runs/{setup.run.run_id}/retry")
    assert response.status_code == 200, response.text
    assert seen[0]["run_id"] == setup.run.run_id


def _failed_retry(setup, *, queued=True, status="failed"):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    queue = SQLAlchemyTaskExecutionRepository(session_factory=setup.actor.factory)
    current = setup.store.repository.get(setup.run.run_id)
    queue.get(current.run_id)
    if queued:
        queue.enqueue(current)
        lease = queue.claim("original-worker", lease_seconds=60, run_id=current.run_id)
        queue.finish(
            current.run_id,
            "original-worker",
            "failed",
            execution_count=lease.execution_count,
            error_code="definite_failure",
        )
    setup.store.close(current.run_id, "failed")
    current = setup.store.repository.get(current.run_id)
    current.status, current.error = status, "original failure"
    current.metadata.update(
        ai_cost_budget_units=40,
        ai_cost_units_total=3,
        runtime_requests={
            "original": {"state": "returned", "result": {"execution_state": "failed"}}
        },
    )
    setup.store.repository.save(current)
    command = setup.store.repository.request_task_control(
        current.run_id, "resume", requested_by=current.user_id
    )
    previous = setup.store.repository.get(current.run_id)
    candidate = copy.deepcopy(previous)
    prepare_xiaox_resume(candidate, requested_by=current.user_id, command_id=command.command_id)
    return previous, candidate, queue


def _retry_snapshot(setup, queue):
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.domain.task_lifecycle.control import SessionBook

    run = setup.store.repository.get(setup.run.run_id)
    task = setup.store.repository.get_task(
        user_id=run.user_id,
        task_id=setup.store.repository._run_task_id(run),
        tenant_id=tenant_id_of_run(run),
    )
    execution = queue.get(run.run_id)
    with setup.actor.factory() as db:
        effects = SessionBook(db).get("agent", tenant_id_of_run(run), run.run_id)
    return (
        run.to_dict(),
        task.to_dict(),
        execution.to_dict() if execution else None,
        effects,
        setup.store.repository.latest_task_control(run.run_id).to_dict(),
    )


@pytest.mark.parametrize("queued", [False, True])
def test_only_explicit_verified_retry_can_requeue_a_closed_failure(control_setup, queued):
    setup = control_setup
    previous, candidate, queue = _failed_retry(setup, queued=queued)
    before = _retry_snapshot(setup, queue)
    assert not setup.store.repository.save_if_unchanged(copy.deepcopy(candidate), previous)
    assert _retry_snapshot(setup, queue) == before
    assert setup.store.repository.save_if_unchanged(candidate, previous, allow_safe_retry=True)
    saved = setup.store.repository.get(previous.run_id)
    assert saved.status == "queued" and saved.error == ""
    assert saved.metadata["xiaox_runtime"] == previous.metadata["xiaox_runtime"]
    assert saved.metadata["runtime_requests"] == previous.metadata["runtime_requests"]
    assert saved.metadata["ai_cost_budget_units"] == 40
    assert saved.metadata["ai_cost_units_total"] == 3
    assert _retry_snapshot(setup, queue)[2:] == before[2:]


@pytest.mark.parametrize(
    "tamper", ["goal", "budget", "calls", "requests", "identity", "generation", "event", "command"]
)
def test_retry_flag_cannot_authorize_other_candidate_changes(control_setup, tamper):
    setup = control_setup
    previous, candidate, queue = _failed_retry(setup)
    if tamper == "goal":
        candidate.metadata["runtime_goal_contract"]["request"]["text"] = "another goal"
    elif tamper == "budget":
        candidate.metadata["ai_cost_units_total"] = 0
    elif tamper == "calls":
        candidate.metadata["xiaox_runtime"]["calls"]["new"] = {"state": "completed"}
    elif tamper == "requests":
        candidate.metadata["runtime_requests"] = {}
    elif tamper == "identity":
        candidate.user_id = "foreign"
    elif tamper == "generation":
        candidate.metadata["xiaox_runtime"]["generation"] += 1
    elif tamper == "event":
        candidate.events[-1].message = "forged event"
    else:
        candidate.metadata["control"]["command_id"] = "unrequested"
    before = _retry_snapshot(setup, queue)
    assert not setup.store.repository.save_if_unchanged(candidate, previous, allow_safe_retry=True)
    assert _retry_snapshot(setup, queue) == before


@pytest.mark.parametrize(
    "blocker",
    [
        "unknown",
        "model",
        "call",
        "coordinator",
        "lease",
        "effects",
        "needs_verification",
        "queue_identity",
        "missing_queue",
    ],
)
def test_retry_proof_rejects_unsettled_or_unowned_work_without_writes(control_setup, blocker):
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import SessionBook

    setup = control_setup
    previous, candidate, queue = _failed_retry(
        setup, status="unknown" if blocker == "unknown" else "failed"
    )
    if blocker in {"model", "call", "coordinator", "missing_queue"}:

        def unsafe(run, metadata):
            if blocker == "model":
                metadata["model_requests"] = {"pending": {"state": "reserved"}}
            elif blocker == "call":
                metadata["calls"] = {
                    "pending": {
                        "state": "claimed",
                        "reservation_state": "held",
                        "reservation_units": 1,
                    }
                }
            elif blocker == "coordinator":
                metadata["coordinator_active"] = True
            else:
                run.metadata["_xiaox_queued_request"] = {"state": "returned"}

        setup.store.update(previous.run_id, unsafe)
    with setup.actor.factory.begin() as db:
        execution = db.get(AgentTaskExecutionRecord, previous.run_id)
        if blocker == "lease":
            execution.lease_owner, execution.lease_expires_at = "late-worker", "9999-01-01"
        elif blocker == "needs_verification":
            execution.last_error_code = "needs_verification"
        elif blocker == "queue_identity":
            execution.task_id = "another-task"
        elif blocker == "missing_queue":
            db.delete(execution)
        elif blocker == "effects":
            book = SessionBook(db)
            body = book.get("agent", tenant_id_of_run(previous), previous.run_id)
            body["effects"] = ["unresolved-write"]
            book.put("agent", tenant_id_of_run(previous), previous.run_id, body)
    previous = setup.store.repository.get(previous.run_id)
    command = setup.store.repository.latest_task_control(previous.run_id)
    candidate = copy.deepcopy(previous)
    prepare_xiaox_resume(candidate, requested_by=previous.user_id, command_id=command.command_id)
    before = _retry_snapshot(setup, queue)
    assert not setup.store.repository.save_if_unchanged(candidate, previous, allow_safe_retry=True)
    assert _retry_snapshot(setup, queue) == before


def test_retry_rolls_back_run_and_events_if_task_projection_fails(control_setup, monkeypatch):
    setup = control_setup
    previous, candidate, queue = _failed_retry(setup)
    before = _retry_snapshot(setup, queue)

    def fail_projection(*args):
        raise RuntimeError("task projection failed")

    monkeypatch.setattr(setup.store.repository, "_save_task_record", fail_projection)
    with pytest.raises(RuntimeError, match="task projection failed"):
        setup.store.repository.save_if_unchanged(candidate, previous, allow_safe_retry=True)
    assert _retry_snapshot(setup, queue) == before


def _read_child_receipt(setup, monkeypatch, *, success):
    dispatched = []

    def dispatch(tool, action, params):
        dispatched.append((tool, action))
        return {
            "success": success,
            "data": [{"model_number": "original"}] if success else [],
            **(
                {}
                if success
                else {
                    "error": "definite read failure",
                    "execution": {
                        "outcome": "not_executed",
                        "committed": False,
                        "effect": "none",
                    },
                }
            ),
        }

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    if success:
        monkeypatch.setattr(
            "app.application.agent_orchestrator.verification_readback.verify_independent_result",
            lambda **_kwargs: {
                "status": "verified",
                "code": "result_verified",
                "checks": [
                    {
                        "check_id": "business_read",
                        "status": "passed",
                        "source": "business_db",
                        "evidence": {"scope": "independent_read"},
                    }
                ],
            },
        )
    bridge = XiaoxToolBridge(setup.store, AgentOrchestrator(repository=setup.store.repository))
    description = bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "products", "action": "query"}
    )
    receipt = bridge.invoke(
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "original-read",
            "tool_id": "products",
            "action": "query",
            "params": {},
            "schema_digest": description["capability"]["schema_digest"],
        },
    )
    return receipt, dispatched


def test_failed_parent_retry_keeps_a_real_verified_child_receipt(
    control_setup, monkeypatch, local_tools
):
    setup = control_setup
    receipt, dispatched = _read_child_receipt(setup, monkeypatch, success=True)
    assert receipt["status"] == "completed" and receipt["verified"] is True
    previous, _, _ = _failed_retry(setup, queued=False)
    frozen = copy.deepcopy(previous.metadata["xiaox_runtime"]["calls"])
    child = setup.store.repository.get(receipt["run_id"]).to_dict()
    monkeypatch.setattr(
        "app.application.agent_runtime.gateway.run_runtime_task",
        lambda **kwargs: {"execution_state": "queued"},
    )
    response = setup.client.post(f"/api/agent/runs/{previous.run_id}/retry")
    assert response.status_code == 202, response.text
    assert setup.store.repository.get(previous.run_id).status == "queued"
    assert setup.store.get(previous.run_id).metadata["calls"] == frozen
    assert setup.store.repository.get(receipt["run_id"]).to_dict() == child
    assert dispatched == [("products", "query")]


@pytest.mark.parametrize("blocker", ["non_retryable", "effects", "lease"])
def test_retry_rechecks_failed_child_control_effects_and_lease(
    control_setup, monkeypatch, local_tools, blocker
):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.domain.task_lifecycle.control import SessionBook

    setup = control_setup
    receipt, dispatched = _read_child_receipt(setup, monkeypatch, success=False)
    assert receipt["status"] == "failed"
    child = setup.store.repository.get(receipt["run_id"])
    child_queue = SQLAlchemyTaskExecutionRepository(session_factory=setup.actor.factory)
    child_queue.get(child.run_id)
    if blocker == "non_retryable":
        child.metadata["non_retryable"] = True
        setup.store.repository.save(child)
    elif blocker == "effects":
        with setup.actor.factory.begin() as db:
            SessionBook(db).put(
                "agent",
                tenant_id_of_run(child),
                child.run_id,
                {"effects": ["original-unsettled-effect"]},
            )
    else:
        child_queue.enqueue(child)
        assert child_queue.claim("still-running", lease_seconds=120, run_id=child.run_id)
    snapshot = setup.store.receipt_snapshot(setup.run.run_id)
    assert snapshot[0]["receipt"]["status"] == "failed"
    assert snapshot[0]["receipt"].get("reconciliation_required") is not True
    previous, candidate, queue = _failed_retry(setup, queued=False)
    before = _retry_snapshot(setup, queue)
    child_before = setup.store.repository.get(child.run_id).to_dict()
    assert not setup.store.repository.save_if_unchanged(candidate, previous, allow_safe_retry=True)
    assert _retry_snapshot(setup, queue) == before
    assert setup.store.repository.get(child.run_id).to_dict() == child_before
    assert dispatched == [("products", "query")]


def test_unknown_parent_never_resumes_either_engine(control_setup, monkeypatch):
    setup = control_setup
    setup.store.close(setup.run.run_id, "interrupted")
    setup.store.update(
        setup.run.run_id, lambda run, metadata: run.metadata.update(non_retryable=True)
    )
    monkeypatch.setattr(
        "app.application.agent_runtime.gateway.run_runtime_task",
        lambda **kwargs: pytest.fail("unknown replay"),
    )
    for operation in ("resume", "retry"):
        response = setup.client.post(f"/api/agent/runs/{setup.run.run_id}/{operation}", json={})
        assert response.status_code == 409
        assert response.json()["error_code"] == "reconciliation_required"


@pytest.mark.parametrize("state", ["reserved", "unknown"])
def test_unsettled_model_request_prevents_control_resume(control_setup, monkeypatch, state):
    setup = control_setup
    setup.store.close(setup.run.run_id, "interrupted")
    setup.store.update(
        setup.run.run_id,
        lambda run, metadata: metadata.update(model_requests={"m1": {"state": state}}),
    )
    monkeypatch.setattr(
        "app.application.agent_runtime.gateway.run_runtime_task",
        lambda **kwargs: pytest.fail("model replay"),
    )
    response = setup.client.post(f"/api/agent/runs/{setup.run.run_id}/resume", json={})
    assert response.status_code == 409
    assert response.json()["error_code"] == "reconciliation_required"


def test_runtime_context_override_and_foreign_principal_are_rejected(control_setup, trusted_actor):
    setup = control_setup
    setup.client.post(f"/api/agent/runs/{setup.run.run_id}/pause")
    response = setup.client.post(
        f"/api/agent/runs/{setup.run.run_id}/resume",
        json={
            "runtime_context": {"tenant_id": "999"},
        },
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "identity_override"
    foreign = trusted_actor(tenant_id=99)
    setup.app.dependency_overrides[require_agent_principal] = lambda: foreign.principal
    response = setup.client.post(f"/api/agent/runs/{setup.run.run_id}/cancel")
    assert response.status_code == 403
    assert setup.store.get(setup.run.run_id).run.status == "paused"


@pytest.mark.parametrize(
    "error_code,expected_code,message",
    [
        (
            "reconciliation_required",
            "reconciliation_required",
            "原任务执行结果尚需核对，暂不能恢复或重试",
        ),
        (
            "owner_changed",
            "owner_changed",
            "任务身份或授权已变化，请确认当前账号与原任务的业务范围",
        ),
        (
            "identity_override",
            "identity_override",
            "续跑不能修改原任务的运行范围，请从原任务继续操作",
        ),
        ("run_inactive", "run_inactive", "终态任务不能恢复；重新执行业务请提交新任务"),
        (
            "binding_conflict",
            "binding_conflict",
            "任务操作未完成，请刷新原任务并核对状态、授权和执行结果",
        ),
        (None, "runtime_control_denied", "任务操作未完成，请刷新原任务并核对状态、授权和执行结果"),
        (
            "traceback private internal details",
            "runtime_control_denied",
            "任务操作未完成，请刷新原任务并核对状态、授权和执行结果",
        ),
        (
            ["private internal error code"],
            "runtime_control_denied",
            "任务操作未完成，请刷新原任务并核对状态、授权和执行结果",
        ),
    ],
)
def test_control_errors_keep_internal_details_out_of_http_responses(
    control_setup, monkeypatch, caplog, error_code, expected_code, message
):
    setup = control_setup
    assert setup.client.post(f"/api/agent/runs/{setup.run.run_id}/pause").status_code == 200
    detail = " ".join(_PRIVATE_CONTROL_MARKERS)
    failure = XiaoxBindingError(error_code, detail) if error_code else ValueError(detail)
    looked_up = []

    def fail_binding(self, run_id):
        looked_up.append(run_id)
        raise failure

    monkeypatch.setattr(XiaoxBindingStore, "get", fail_binding)
    monkeypatch.setattr(
        "app.application.agent_runtime.gateway.run_runtime_task",
        lambda **kwargs: pytest.fail("denied control cannot restart the task"),
    )
    with caplog.at_level("WARNING", logger="app.fastapi_routes.domains.agent.route_support"):
        response = setup.client.post(f"/api/agent/runs/{setup.run.run_id}/resume", json={})
    assert response.status_code == 409
    assert response.json()["error_code"] == expected_code
    assert looked_up == [setup.run.run_id]
    for marker in _PRIVATE_CONTROL_MARKERS:
        assert marker not in response.text
    assert response.json()["message"] == message
    assert response.json()["success"] is False
    assert setup.store.repository.get(setup.run.run_id).status == "paused"
    assert any(record.exc_info and record.exc_info[1] is failure for record in caplog.records)


@pytest.mark.parametrize(
    "binding_error", [False, True], ids=["released-parent-budget", "paused-child-binding-error"]
)
def test_child_cannot_retry_or_resume_after_releasing_parent_budget(
    control_setup, monkeypatch, caplog, binding_error
):
    setup = control_setup
    bridge = XiaoxToolBridge(setup.store, setup.orchestrator)
    receipt = bridge.invoke(
        setup.grant.mcp_token,
        "execute_action",
        {
            "schema_digest": bridge.invoke(
                setup.grant.mcp_token,
                "capability_describe",
                {"tool_id": "customers", "action": "create"},
            )["capability"]["schema_digest"],
            "call_id": "write",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    child = setup.store.repository.get(receipt["run_id"])
    if binding_error:
        assert setup.client.post(f"/api/agent/runs/{child.run_id}/pause").status_code == 200
    else:
        for status in ("queued", "running"):
            child.status = status
            setup.store.repository.save(child)
        child.status = "failed"
        setup.store.repository.save(child)
        setup.store.receipt_snapshot(setup.run.run_id)
    expected_status = "paused" if binding_error else "failed"
    assert setup.store.repository.get(child.run_id).status == expected_status
    monkeypatch.setattr(AgentOrchestrator, "retry_run", lambda *a, **k: pytest.fail("child replay"))
    denied = setup.client.post(f"/api/agent/runs/{child.run_id}/retry")
    assert denied.status_code == 409
    assert denied.json()["error_code"] == "xiaox_child_retry_forbidden"
    assert denied.json()["parent_run_id"] == setup.run.run_id
    assert denied.json()["message"] == "请先核对原父任务；不能绕过父任务预算重新执行子任务"
    looked_up = []
    failure = XiaoxBindingError("binding_missing", " ".join(_PRIVATE_CONTROL_MARKERS))
    if binding_error:

        def fail_parent_binding(self, run_id):
            looked_up.append(run_id)
            raise failure

        monkeypatch.setattr(XiaoxBindingStore, "get", fail_parent_binding)
    with caplog.at_level("WARNING", logger="app.fastapi_routes.domains.agent.route_support"):
        denied = setup.client.post(f"/api/agent/runs/{child.run_id}/resume", json={})
    assert denied.status_code == 409
    assert denied.json()["error_code"] == "xiaox_parent_control_required"
    assert denied.json()["parent_run_id"] == setup.run.run_id
    for marker in _PRIVATE_CONTROL_MARKERS:
        assert marker not in denied.text
    assert denied.json()["message"] == "请从原父任务恢复，原子任务授权或预算不能单独重建"
    assert setup.store.repository.get(child.run_id).status == expected_status
    if binding_error:
        assert looked_up == [setup.run.run_id]
        assert any(record.exc_info and record.exc_info[1] is failure for record in caplog.records)


def test_parent_resume_preserves_original_child_approval_and_reservation(
    control_setup, monkeypatch
):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    setup = control_setup
    set_task_execution_repository_for_tests(
        SQLAlchemyTaskExecutionRepository(session_factory=setup.actor.factory)
    )
    bridge = XiaoxToolBridge(setup.store, setup.orchestrator)
    receipt = bridge.invoke(
        setup.grant.mcp_token,
        "execute_action",
        {
            "schema_digest": bridge.invoke(
                setup.grant.mcp_token,
                "capability_describe",
                {"tool_id": "customers", "action": "create"},
            )["capability"]["schema_digest"],
            "call_id": "write",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    assert setup.client.post(f"/api/agent/runs/{setup.run.run_id}/pause").status_code == 200
    denied = setup.client.post(f"/api/agent/runs/{receipt['run_id']}/resume", json={})
    assert denied.status_code == 409

    def runtime(**kwargs):
        setup.store.update(
            setup.run.run_id, lambda run, metadata: setattr(run, "status", "waiting_user")
        )
        return {"ok": False, "runtime": "xiaox", "execution_state": "waiting_user"}

    monkeypatch.setattr("app.application.agent_runtime.gateway.run_runtime_task", runtime)
    response = setup.client.post(
        f"/api/agent/runs/{setup.run.run_id}/resume", json={"request_id": "parent-resume"}
    )
    assert response.status_code == 202, response.text
    child = setup.store.repository.get(receipt["run_id"])
    assert child.status == "waiting_user"
    assert child.tool_calls == []
    call = setup.store.get(setup.run.run_id).metadata["calls"]["write"]
    assert call["reservation_state"] == "held"
    assert call["reservation_units"] > 0
