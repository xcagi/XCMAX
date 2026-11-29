from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator import (
    InMemoryAgentRunRepository,
    set_agent_run_repository_for_tests,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.task_background import apply_approved_step
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
    set_task_execution_repository_for_tests,
)
from app.application.agent_orchestrator.task_models import AgentTask
from app.fastapi_routes.mobile_extensions.routes_tasks import TaskRoutes, task_summary
from app.infrastructure.auth.agent_principal import AgentPrincipal, require_agent_principal


@pytest.fixture
def native():
    repo = InMemoryAgentRunRepository()
    set_agent_run_repository_for_tests(repo)
    set_task_execution_repository_for_tests(InMemoryTaskExecutionRepository())
    app = FastAPI()
    app.include_router(TaskRoutes(SimpleNamespace(), lambda: None).router, prefix="/api/mobile/v1")
    app.dependency_overrides[require_agent_principal] = lambda: AgentPrincipal(
        user_id="owner", tenant_id="tenant"
    )
    yield TestClient(app), repo
    set_agent_run_repository_for_tests(None)
    set_task_execution_repository_for_tests(None)


def test_mobile_reads_the_original_desktop_task_and_later_execution_receipt(native):
    client, repo = native
    step = AgentStep(
        "update_inventory",
        "business_db",
        "write",
        params={"entity": "products", "operation": "upsert", "payload": {"model": "SKU-1"}},
        risk="medium",
        status="waiting_user",
    )
    original = AgentRun(
        user_id="owner",
        message="跨端库存任务",
        status="waiting_user",
        steps=[step],
        metadata={
            "runtime_context": {
                "tenant_id": "tenant",
                "task_id": "shared-task",
                "conversation_id": "shared-conversation",
            }
        },
    )
    apply_task_context(original, original.metadata["runtime_context"])
    original.add_event(
        "step.waiting_user",
        data={
            "step_id": step.step_id,
            "tool_id": step.tool_id,
            "action": step.action,
            "risk": step.risk,
            "idempotent": step.idempotent,
        },
    )
    repo.save(original)
    waiting = client.get("/api/mobile/v1/workspace/agent/tasks/shared-task")
    assert waiting.status_code == 200
    before = waiting.json()["data"]
    assert before["task_id"] == "shared-task"
    assert before["conversation_id"] == "shared-conversation"
    assert before["status"] == "waiting_user"
    assert before["approval_required"] is True
    assert before["approval_status"] == "pending"
    assert before["attention_state"] == "approval_required"
    assert before["active_run_id"] == before["active_run"]["run_id"] == original.run_id

    # The original runtime changes state, then both client surfaces read the
    # same persisted identity and result. No mobile task mirror is created.
    apply_approved_step(original, step, approved_by="owner")
    for status in ("queued", "running"):
        original.status = status
        repo.save(original)
    receipt = {"success": True, "execution_status": "committed", "receipt_id": "inventory-1"}
    step.status = original.status = "completed"
    step.output = dict(receipt)
    original.tool_calls.append(
        ToolCall(
            step.step_id,
            step.node_id,
            step.tool_id,
            step.action,
            params=dict(step.params),
            status="completed",
            output=dict(receipt),
        )
    )
    repo.save(original)
    completed = client.get("/api/mobile/v1/workspace/agent/tasks/shared-task")
    assert completed.status_code == 200
    after = completed.json()["data"]
    assert after["task_id"] == before["task_id"]
    assert after["conversation_id"] == before["conversation_id"]
    assert after["status"] == "completed"
    assert after["attention_state"] == "result_unread"
    assert after["active_run_id"] == before["active_run_id"]
    assert after["execution_status"] == "completed"
    assert after["approval_status"] == "approved"
    assert after["approval_required"] is False
    assert after["active_run"]["tool_calls"][0]["output"] == receipt
    assert after["active_run"]["tool_calls"][0]["call_id"] == original.tool_calls[0].call_id
    assert len(repo.list_tasks(user_id="owner", tenant_id="tenant")) == 1


@pytest.mark.parametrize("attention", ["", "approval_required"])
def test_mobile_does_not_infer_approval_from_a_legacy_waiting_task(native, attention):
    client, repo = native
    repo.save_task(
        AgentTask(
            task_id="legacy-wait",
            user_id="owner",
            tenant_id="tenant",
            title="旧等待任务",
            status="waiting_user",
            attention_state=attention,
        )
    )
    response = client.get("/api/mobile/v1/workspace/agent/tasks/legacy-wait")
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["status"] == "waiting_user"
    assert payload["approval_status"] == "unknown"
    assert payload["approval_required"] is False
    assert payload["attention_state"] == ""
    assert payload["capabilities"].get("approve", False) is False


def test_mobile_summary_projects_original_attempt_and_run_identity():
    original = AgentTask(
        task_id="task-1",
        user_id="owner",
        tenant_id="tenant",
        title="同一任务",
        conversation_id="conversation-1",
        active_run_id="run-2",
        attempt=2,
    )
    summary = task_summary(original)
    for key in ("task_id", "conversation_id", "active_run_id", "attempt", "updated_at", "status"):
        assert summary[key] == original.to_dict()[key]


@pytest.mark.parametrize("suffix", ["", "/read", "/archive"])
def test_native_task_preserves_desktop_tenant_boundary(native, suffix):
    client, repo = native
    task = AgentTask(task_id="private", user_id="owner", tenant_id="other", title="private")
    repo.save_task(task)
    before = task.to_dict()
    response = client.request(
        "POST" if suffix else "GET", f"/api/mobile/v1/workspace/agent/tasks/private{suffix}"
    )
    assert response.status_code == 404
    assert repo.get_task(user_id="owner", tenant_id="other", task_id="private").to_dict() == before


@pytest.mark.parametrize("action", ["pause", "resume", "cancel", "retry", "continue"])
def test_native_run_cannot_control_another_mod(native, action):
    client, repo = native
    run = AgentRun(
        user_id="owner",
        message="private",
        status="running",
        metadata={
            "runtime_context": {
                "tenant_id": "tenant",
                "_mod_authorization": {"mod_id": "private-mod"},
            }
        },
    )
    repo.save(run)
    before = run.to_dict()
    response = client.post(f"/api/mobile/v1/workspace/agent/runs/{run.run_id}/{action}", json={})
    assert response.status_code in {403, 404}
    assert repo.get(run.run_id).to_dict() == before


def test_native_task_surface_keeps_original_auth_dependency(native):
    client, _ = native
    client.app.dependency_overrides.clear()
    response = client.get("/api/mobile/v1/workspace/agent/tasks/private")
    assert response.status_code == 401
    assert client.post("/api/mobile/v1/workspace/agent/runs", json={}).status_code == 404
