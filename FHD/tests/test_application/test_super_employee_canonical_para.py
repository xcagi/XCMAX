"""Reconcile the original accepted Para action through the existing core observer."""

from __future__ import annotations

import copy
import json
import uuid

import httpx
import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.resume_transaction import retry_and_enqueue
from app.application.agent_orchestrator.verification_recovery import (
    reverify_run,
    verification_can_finalize,
)
from app.application.codex_super_employee_service import CodexSuperEmployeeService
from app.application.super_employee import canonical
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_super_employee_canonical import core as core
from tests.test_application.test_super_employee_dispatch_recovery import _ack


def approve_queued(core, response):
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    queue = SQLAlchemyTaskExecutionRepository(session_factory=core.actor.factory)
    queued = approve_and_enqueue(
        core.repo,
        queue,
        run_id=response["run_id"],
        token=response["approval"]["grant"],
        principal_id=str(core.actor.user_id),
        runtime_context={},
    )
    claim = queue.claim("fixture-original-worker", run_id=queued.run_id, lease_seconds=60)
    AgentTaskDispatcher(run_repository=core.repo, execution_repository=queue)._execute_claim(
        claim, "fixture-original-worker"
    )
    return core.repo.get(queued.run_id)


@pytest.mark.parametrize("mutation", [None, "plan", "device", "remote_task"])
def test_para_original_receipt_reverification_never_dispatches_again(
    core, monkeypatch, tmp_path, mutation
):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "para")
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "https://para.test")
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", "fixture-token")
    observed = []
    source = {"id": "task-original", "status": "running"}

    def http(request):
        observed.append((request.method, request.url.path))
        if request.url.path == "/api/health":
            return httpx.Response(200, json={"task_request_recovery_version": 1})
        if request.url.path == "/api/devices":
            return httpx.Response(
                200,
                json={
                    "devices": [
                        {
                            "id": "device-0",
                            "name": "worker",
                            "status": "online",
                            "devTool": "codex",
                            "tools": [{"toolName": "codex", "status": "idle"}],
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path == "/api/tasks":
            return _ack(request)
        assert request.method == "GET" and request.url.path == "/api/tasks/task-original"
        return httpx.Response(200, json={"task": source})

    service = CodexSuperEmployeeService(
        storage_root=tmp_path / "para",
        http_client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(http), trust_env=False
        ),
    )
    core.service = service
    monkeypatch.setattr(canonical, "external_service", lambda tool: service)
    monkeypatch.setattr(
        service, "_compose_direct_chat_reply", lambda *args: pytest.fail("Para fell back to CLI")
    )
    core.context.update(mode="task", force_cli_direct=False, request_id="para-" + uuid.uuid4().hex)
    response = service.invoke(
        user_id=core.actor.user_id, message="original Para task", context=core.context
    )
    original = approve_queued(core, response)
    assert original.status == "blocked", original.error
    assert observed.count(("POST", "/api/tasks")) == 1
    raw_receipt = copy.deepcopy(original.tool_calls[0].output)
    waiting = reverify_run(
        core.repo, original.run_id, runtime_context=core.context, require_stopped_queue=True
    )
    assert waiting.metadata["verification"]["accepted"] is False
    source["status"] = "completed"
    request = service._messages.read_dispatch_request(
        core.actor.user_id, core.context["request_id"]
    )
    receipt = request["dispatch_receipt"]
    if mutation == "plan":
        receipt["plan"][0]["body"]["device_id"] = "another-device"
    elif mutation == "device":
        receipt["devices"][0]["subtask_id"] = "another-subtask"
    elif mutation == "remote_task":
        source["id"] = "another-task"
    # Lifecycle metadata can evolve; the original task/plan/device identity cannot.
    service._dispatching._persist_receipt(request, {**receipt, "task_status": "completed"})
    verified = reverify_run(
        core.repo, original.run_id, runtime_context=core.context, require_stopped_queue=True
    )
    assert verified.metadata["verification"]["accepted"] is (mutation is None), json.dumps(
        verified.metadata["verification"]
    )
    assert verified.tool_calls[0].output == raw_receipt
    if mutation is None:
        assert verification_can_finalize(verified)
        queued = retry_and_enqueue(
            core.repo,
            run_id=verified.run_id,
            principal_id=str(core.actor.user_id),
            runtime_context={},
        )
        finished = AgentOrchestrator(repository=core.repo).execute_dispatched_run(queued.run_id)
        assert finished.status == "completed", finished.error
        assert finished.tool_calls[0].output == raw_receipt
        assert len(finished.tool_calls) == finished.steps[0].attempt_count == 1
    assert observed.count(("POST", "/api/tasks")) == 1
