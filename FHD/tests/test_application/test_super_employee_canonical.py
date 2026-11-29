"""External tools use the real SQL core and live administrator authorization."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.approval_grant import consume_approval_grant
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.application.super_employee import canonical
from app.application.super_employee.profiles import CLAUDE_PROFILE, CODEX_PROFILE
from app.application.super_employee_service import SuperEmployeeService
from app.db.models.user import Session as UserSession
from app.domain.app_pure.execution_scope import FACTORY_TOKEN_ENV, factory_context
from app.fastapi_routes.domains.agent.route_support import request_runtime_context
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def core(trusted_actor, monkeypatch, tmp_path):
    actor = trusted_actor(role="admin", tier="admin", tenant_id=None)
    with actor.factory.begin() as db:
        session = db.get(UserSession, actor.session_row_id)
        session.account_kind, session.market_is_admin = "admin", True
    context = request_runtime_context(actor.request)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository._agent_run_repository", repo
    )
    service = SuperEmployeeService(CODEX_PROFILE, storage_root=tmp_path / "messages")
    monkeypatch.setattr(canonical, "external_service", lambda tool: service)
    # Keep the real executor, registry, approval, SQL and verification paths.
    # Process isolation has its own tests; native effects here are fixture callbacks.
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_process.execute_isolated",
        lambda executor, step, context, deadline: executor.execute(step, runtime_context=context),
    )
    monkeypatch.setattr(service, "_fetch_para_task", lambda task: None)
    context.update(request_id="original-request", mode="chat", force_cli_direct=True)
    return SimpleNamespace(actor=actor, repo=repo, service=service, context=context)


def approve(core, response):
    run = core.repo.get(response["run_id"])
    assert response.get("approval"), run.error
    claims = consume_approval_grant(
        response["approval"]["grant"], run=run, principal_id=str(core.actor.user_id)
    )
    return AgentOrchestrator(repository=core.repo).continue_run(
        run.run_id,
        approved_by=str(core.actor.user_id),
        approved_step_id=claims["step_id"],
        runtime_context=core.context,
    )


def test_public_invocation_requires_real_actor_and_current_admin(core, trusted_actor, monkeypatch):
    monkeypatch.setattr(core.service, "_invoke_native", lambda **kw: pytest.fail("native bypass"))
    response = core.service.invoke(user_id=core.actor.user_id, message="task", context={})
    assert response["error_code"] == "super_employee_identity_required"
    enterprise = trusted_actor(role="user")
    monkeypatch.setenv(FACTORY_TOKEN_ENV, "factory-secret-canary")
    response = core.service.invoke(
        user_id=enterprise.user_id, message="task", context=factory_context(base=enterprise.context)
    )
    assert response["error_code"] == "super_employee_admin_required"
    assert not core.repo.list_recent()


def test_public_sync_and_stream_share_waiting_sql_run_without_native_execution(core, monkeypatch):
    monkeypatch.setattr(core.service, "_invoke_native", lambda **kw: pytest.fail("native bypass"))
    monkeypatch.setattr(
        core.service, "_invoke_native_stream", lambda **kw: pytest.fail("stream bypass")
    )
    monkeypatch.setenv(FACTORY_TOKEN_ENV, "factory-secret-canary")
    context = factory_context(base=core.context)
    first = core.service.invoke(user_id=core.actor.user_id, message="task", context=context)

    async def stream():
        return [
            event
            async for event in core.service.invoke_stream(
                user_id=core.actor.user_id, message="task", context=context
            )
        ]

    events = asyncio.run(stream())
    assert (
        first["execution_state"] == events[-1]["result"]["execution_state"] == "waiting_approval"
    ), core.repo.get(first["run_id"]).error
    assert first["run_id"] == events[-1]["result"]["run_id"]
    assert first["success"] is False and first["dispatch"]["accepted"] is False
    assert not any(event["type"] == "token" for event in events)
    run = core.repo.get(first["run_id"])
    assert run.metadata["persistence"]["durable"] is True
    assert run.steps[0].risk == "high" and run.steps[0].idempotent is False
    assert run.steps[0].attempt_count == 0 and run.tool_calls == []
    assert (
        first["state_dimensions"]
        == events[-1]["result"]["state_dimensions"]
        == (run_state_dimensions(run))
    )
    assert first["state_dimensions"]["approval_status"] == "pending"
    assert first["state_dimensions"]["execution_status"] == "not_started"
    assert "factory-secret-canary" not in json.dumps(run.to_dict())
    assert len(core.repo.list_recent()) == 1
    assert (
        core.service._messages.read_dispatch_request(core.actor.user_id, "original-request") is None
    )
    changed = core.service.invoke(
        user_id=core.actor.user_id, message="another task", context=context
    )
    assert changed["error_code"] == "execution_idempotency_conflict"


def test_real_approval_dispatches_once_through_default_executor_and_verifies_outbox(
    core, monkeypatch
):
    calls = []
    native = core.service._invoke_native

    def claimed_dimensions(**kwargs):
        result = native(**kwargs)
        result["state_dimensions"] = {"delivery_status": "delivered", "execution_status": "failed"}
        return result

    monkeypatch.setattr(core.service, "_invoke_native", claimed_dimensions)
    monkeypatch.setattr(
        core.service,
        "_compose_direct_chat_reply",
        lambda text, ctx: (calls.append((text, ctx)) or "original output", "codex_cli"),
    )
    initial = core.service.invoke(user_id=core.actor.user_id, message="task", context=core.context)
    assert calls == []
    completed = approve(core, initial)
    assert completed.status == "completed", (
        completed.error,
        completed.steps[0].output,
        completed.tool_calls[0].metadata.get("verification") if completed.tool_calls else None,
    )
    assert len(calls) == 1
    assert len(completed.tool_calls) == 1
    assert completed.tool_calls[0].tool_id == "super_employee"
    replay = core.service.invoke(user_id=core.actor.user_id, message="task", context=core.context)
    assert replay["run_id"] == completed.run_id and replay["success"] is True
    assert replay["assistant_message"]["body"] == "original output"
    assert replay["state_dimensions"] == run_state_dimensions(completed)
    assert replay["state_dimensions"]["execution_status"] == "completed"
    assert replay["state_dimensions"]["delivery_status"] == "ready"
    assert len(calls) == 1
    request = core.service._messages.read_dispatch_request(core.actor.user_id, "original-request")
    assert request["raw_context"]["agent_run_id"] == completed.run_id
    assert "_actor_authorization" not in request["raw_context"]


def test_group_adapter_preserves_core_approval_dimensions_without_using_input_claims(
    core, monkeypatch
):
    from app.application.group_chat.employee_transport import EmployeeTransport
    from app.application.group_chat.protocols import EmployeeProviders

    monkeypatch.setattr(core.service, "_invoke_native", lambda **kw: pytest.fail("native bypass"))
    adapter = EmployeeTransport(
        EmployeeProviders(relay=lambda: None, super_employee=lambda employee: core.service),
        lambda **kwargs: pytest.fail("direct relay bypass"),
        runtime_context=core.context,
    )
    response = adapter.invoke_super_employee_task(
        employee_id=CODEX_PROFILE.employee_id,
        task="original group task",
        input_data={"state_dimensions": {"approval_status": "approved"}},
        user_id=core.actor.user_id,
    )
    run = core.repo.get(response["agent_run_id"])
    assert response["status"] == "waiting_approval" and response["success"] is False
    assert response["state_dimensions"] == run_state_dimensions(run)
    assert response["state_dimensions"]["approval_status"] == "pending"
    assert run.tool_calls == []


def test_accepted_para_receipt_never_becomes_completed(core, monkeypatch):
    core.context.update(mode="task", force_cli_direct=False)
    calls = []

    def dispatch(request):
        calls.append(request["request_id"])
        return core.service._dispatching._persist_receipt(
            request,
            {
                "status": "accepted",
                "accepted": True,
                "dispatcher": "para_api",
                "task_id": "remote-original",
            },
        )

    monkeypatch.setattr(core.service, "_dispatch", dispatch)
    initial = core.service.invoke(user_id=core.actor.user_id, message="task", context=core.context)
    pending = approve(core, initial)
    assert pending.status != "completed"
    assert calls == ["original-request"]
    replay = core.service.invoke(user_id=core.actor.user_id, message="task", context=core.context)
    assert replay["execution_state"] == "queued"
    assert replay["success"] is False
    assert replay["dispatch"]["status"] == "accepted"
    assert calls == ["original-request"]


@pytest.mark.parametrize("mutate_request_context", [False, True])
def test_approved_claude_turns_resume_only_the_admitted_conversation(
    core, monkeypatch, tmp_path, mutate_request_context
):
    from app.application.ai_chat.dialogue_memory import bind_chat_turn_context

    service = SuperEmployeeService(CLAUDE_PROFILE, storage_root=tmp_path / "claude-messages")
    monkeypatch.setattr(canonical, "external_service", lambda tool: service)
    monkeypatch.setattr(
        "app.application.super_employee_service.get_app_data_dir", lambda: tmp_path / "sessions"
    )
    monkeypatch.setattr(service, "_cli_path", lambda: "fixture-claude")
    monkeypatch.setattr(service, "_cli_workspace", lambda context: str(tmp_path))
    monkeypatch.setenv(f"{CLAUDE_PROFILE.env_tool_prefix}_CONVERSATION", "1")
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "tool-idempotency.sqlite"))
    core.context.pop("force_cli_direct")
    attempts = []
    session_ids = ["cli-session-a", "cli-session-b", "cli-session-a"]

    def run_cli(cmd, cwd, idle, cap):
        attempts.append(cmd)
        return (
            0,
            json.dumps(
                {
                    "type": "result",
                    "result": "original reply",
                    "session_id": session_ids[len(attempts) - 1],
                }
            ),
            "",
            "",
        )

    monkeypatch.setattr(service, "_run_cli_idle", run_cli)
    admitted = []
    for index, conversation in enumerate(("conversation-a", "conversation-b", "conversation-a")):
        request_id = f"conversation-request-{index}"
        core.context.update(
            request_id=request_id,
            conversation_id=conversation,
            session_id=conversation,
            turn_id=request_id,
        )
        bind_chat_turn_context("Describe the current draft.", core.context)
        submitted_context = dict(core.context)
        response = service.invoke(
            user_id=core.actor.user_id,
            message="Describe the current draft.",
            context=submitted_context,
        )
        assert response["execution_state"] == "waiting_approval"
        assert len(attempts) == index
        original = core.repo.get(response["run_id"])
        if mutate_request_context:
            submitted_context.update(
                conversation_id="foreign-conversation",
                session_id="foreign-conversation",
                tenant_id="foreign-tenant",
                _actor_authorization={},
            )
        completed = approve(core, response)
        assert len(attempts) == index + 1
        assert completed.status == "completed", (completed.error, completed.steps[0].output)
        assert len(completed.tool_calls) == 1
        for key in (
            "conversation_id",
            "user_id",
            "actor_id",
            "tenant_id",
            "session_id",
            "_actor_authorization",
        ):
            assert completed.metadata["runtime_context"].get(key) == original.metadata[
                "runtime_context"
            ].get(key)
        admitted.append((completed.run_id, request_id, conversation))

    resumes = [cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None for cmd in attempts]
    assert resumes == [None, None, "cli-session-a"]
    assert json.loads(service._session_store_path().read_text()) == {
        "claude_code:conversation-a": {"session_id": "cli-session-a"},
        "claude_code:conversation-b": {"session_id": "cli-session-b"},
    }
    for run_id, request_id, conversation in admitted:
        dispatch = service._messages.read_dispatch_request(core.actor.user_id, request_id)
        assert dispatch["raw_context"]["conversation_id"] == conversation
        assert dispatch["raw_context"]["agent_run_id"] == run_id
        assert "_actor_authorization" not in dispatch["raw_context"]
    replay = service.invoke(
        user_id=core.actor.user_id, message="Describe the current draft.", context=core.context
    )
    assert replay["success"] is True and replay["run_id"] == admitted[-1][0]
    assert len(attempts) == 3


def test_factory_rotation_cannot_use_old_approval(core, monkeypatch):
    monkeypatch.setenv(FACTORY_TOKEN_ENV, "first-capability")
    context = factory_context(base=core.context)
    initial = core.service.invoke(user_id=core.actor.user_id, message="task", context=context)
    monkeypatch.setenv(FACTORY_TOKEN_ENV, "replacement-capability")
    monkeypatch.setattr(
        core.service, "_invoke_native", lambda **kw: pytest.fail("revoked capability")
    )
    stopped = approve(core, initial)
    assert stopped.status in {"blocked", "failed"}
    assert not stopped.tool_calls


def test_platform_scope_exception_never_admits_business_mutations_without_tenant(core):
    from app.application.capability_catalog import _approval_required_actions, workflow_registry

    registry = workflow_registry(core.context)
    approvals = _approval_required_actions(registry)
    assert approvals == {("super_employee", "execute")}
    assert "create" not in registry.get("customers", {}).get("actions", {})
    assert "create" not in registry.get("products", {}).get("actions", {})


@pytest.mark.parametrize(
    "restriction",
    [
        {"employee_tool_allowlist": ["products.search"]},
        {"_credential_authorization": {"key_id": "missing-narrow-key"}},
    ],
)
def test_public_adapter_preserves_original_narrow_authorization(core, monkeypatch, restriction):
    monkeypatch.setattr(
        core.service, "_invoke_native", lambda **kwargs: pytest.fail("scope was widened")
    )
    response = core.service.invoke(
        user_id=core.actor.user_id, message="task", context={**core.context, **restriction}
    )
    run = core.repo.get(response["run_id"])
    assert run.status in {"failed", "blocked"}
    assert not run.tool_calls and not response.get("approval")
    for key, value in restriction.items():
        assert run.metadata["runtime_context"][key] == value
