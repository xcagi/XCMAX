"""The existing encrypted mobile relay API projects its canonical SQL task."""

from __future__ import annotations

import copy
import uuid
from typing import Any

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.mobile_relay_ports import RelayTaskConflict
from app.application.super_employee import canonical
from app.application.super_employee.relay import PROFILE_RELAY_KINDS, CanonicalRelayRequired


def project_existing(task: dict[str, Any] | None) -> dict[str, Any] | None:
    """An owned original queue receipt remains readable after session renewal."""
    from app.application.super_employee.relay import ORIGIN_KEY, is_bound_payload

    if not task or not is_bound_payload(task.get("payload")):
        return task
    payload = dict(task["payload"])
    origin = payload.pop(ORIGIN_KEY)
    if (
        str(task.get("created_by_user_id")) != origin.get("user_id")
        or task.get("relay_id") != origin.get("relay_id")
        or task.get("kind") != origin.get("kind")
        or canonical_hash(payload) != origin.get("payload_sha256")
    ):
        return task
    return {**task, "canonical": True, "agent_run_id": origin["run_id"]}


def _repository():
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        raise CanonicalRelayRequired("外部工具需要持久执行内核")
    return repository


def _authorize(context, user_id):
    if canonical.execution_denial(context) is not None or str(context.get("user_id")) != str(
        user_id
    ):
        raise CanonicalRelayRequired("外部工具需要当前管理端可信登录会话")


def _owned_run(repository, *, run_id, user_id, context, encrypted_only=True):
    run = repository.get(run_id) if run_id else None
    if (
        run is None
        or run.user_id != str(user_id)
        or len(run.steps) != 1
        or str(run.metadata.get("runtime_context", {}).get("tenant_id") or "")
        != str(context.get("tenant_id") or "")
        or (run.steps[0].tool_id, run.steps[0].action) != ("super_employee", "execute")
        or (encrypted_only and run.steps[0].params.get("transport") != "encrypted_relay")
    ):
        return None
    return run


def project(run, *, relay_service) -> dict[str, Any]:
    from app.application.agent_orchestrator.approval_grant import issue_approval_grant
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    step = run.steps[0]
    relay = step.params["relay"]
    receipt = (step.output.get("external_receipt") or {}).get("dispatch") or {}
    original = (
        relay_service.get_task(user_id=int(run.user_id), task_id=str(receipt.get("task_id") or ""))
        if receipt.get("task_id")
        else None
    )
    task = (
        dict(original)
        if original is not None
        else {
            "task_id": run.run_id,
            "status": "waiting_approval" if run.status == "waiting_user" else run.status,
            "payload": copy.deepcopy(relay["payload"]),
            "result": {},
            "created_by_user_id": int(run.user_id),
            "created_at": run.created_at,
            "message": str(run.error or "原加密任务等待审批，尚未派发至桌面。"),
        }
    )
    task.update(
        canonical=True,
        agent_run_id=run.run_id,
        client_request_id=relay["client_request_id"],
        relay_id=relay["relay_id"],
        kind=PROFILE_RELAY_KINDS[step.params["tool"]],
        state_dimensions=run_state_dimensions(run),
    )
    if run.status == "waiting_user":
        task.update(
            requires_approval=True, approval=issue_approval_grant(run, principal_id=run.user_id)
        )
    return task


def submit(
    *, user_id, relay_id, kind, payload, client_request_id, context, relay_service
) -> dict[str, Any] | None:
    from app.application.desktop_relay.e2ee import is_envelope
    from app.domain.shared_services.mobile_relay_tasks import _request_task_id

    _authorize(context, user_id)
    if not is_envelope(payload):
        raise ValueError("relay payload must be end-to-end encrypted")
    client_request_id = client_request_id or uuid.uuid4().hex
    _request_task_id(user_id, relay_id, client_request_id)
    if not any(
        item.get("relay_id") == relay_id and item.get("status") == "paired"
        for item in relay_service.list_desktops(user_id=user_id)
    ):
        return None
    tool = next((tool for tool, wire in PROFILE_RELAY_KINDS.items() if wire == kind), None)
    if tool is None:
        raise ValueError("unsupported external relay kind")
    relay = {
        "relay_id": relay_id,
        "client_request_id": client_request_id,
        "payload": copy.deepcopy(payload),
    }
    response = canonical.submit(
        canonical.external_service(tool),
        user_id=user_id,
        message=f"执行已加密的 {kind.removesuffix('.invoke')} 桌面任务",
        context={
            **context,
            "request_id": canonical_hash([relay_id, client_request_id]),
            "source": "mobile_encrypted_relay",
            "mode": "task",
        },
        encrypted_relay=relay,
    )
    if response.get("error_code") == "execution_idempotency_conflict":
        raise RelayTaskConflict("原请求已绑定其他加密任务")
    if not response.get("run_id"):
        raise CanonicalRelayRequired(str(response.get("message") or "原任务授权不可用"))
    return project(_repository().get(response["run_id"]), relay_service=relay_service)


def lookup(
    *, user_id, context, relay_service, run_id="", relay_id="", client_request_id=""
) -> dict[str, Any] | None:
    _authorize(context, user_id)
    repository = _repository()
    if not run_id:
        identity = {"relay_id": relay_id, "client_request_id": client_request_id}
        task = repository.get_task(
            user_id=str(user_id),
            tenant_id=str(context.get("tenant_id") or ""),
            task_id=canonical.external_task_id(user_id, "", "", identity),
        )
        run_id = task.active_run_id if task else ""
    run = _owned_run(repository, run_id=run_id, user_id=user_id, context=context)
    return project(run, relay_service=relay_service) if run is not None else None


def cancel(*, user_id, task_id, context, relay_service) -> dict[str, Any] | None:
    """Cancel the owned original core task and preserve relay's claimed/unknown contract."""
    from app.application.agent_orchestrator import AgentOrchestrator

    _authorize(context, user_id)
    repository = _repository()
    original = project_existing(relay_service.get_task(user_id=user_id, task_id=task_id))
    if original is not None and original.get("canonical") is not True:
        return None
    run = _owned_run(
        repository,
        run_id=original["agent_run_id"] if original else task_id,
        user_id=user_id,
        context=context,
        encrypted_only=original is None,
    )
    if run is None:
        return None
    receipt = (run.steps[0].output.get("external_receipt") or {}).get("dispatch") or {}
    if original is not None and receipt.get("task_id") != original["task_id"]:
        return None
    controlled = AgentOrchestrator(repository=repository).cancel_run(
        run.run_id, requested_by=str(user_id)
    )
    if controlled is None:
        return None
    # Re-read the canonical receipt after cancellation to include a dispatch that
    # finished concurrently. Its existing queue preserves unknown once claimed.
    receipt = (controlled.steps[0].output.get("external_receipt") or {}).get("dispatch") or {}
    if receipt.get("task_id"):
        task = relay_service.cancel_task(user_id=user_id, task_id=receipt["task_id"])
        return project_existing(task)
    return project(controlled, relay_service=relay_service)
