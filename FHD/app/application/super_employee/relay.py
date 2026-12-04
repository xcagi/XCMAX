"""Bind the existing desktop queue to an approved canonical external-tool call."""

from __future__ import annotations

import copy
import json

from cryptography.fernet import InvalidToken

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.infrastructure.auth.agent_mod_scope import _actor_proof, actor_binding_is_sealed
from app.utils.operational_errors import RECOVERABLE_ERRORS

PROFILE_RELAY_KINDS = {
    "codex": "codex.invoke",
    "claude_code": "claude.invoke",
    "cursor_agent": "cursor.invoke",
    "trae": "trae.invoke",
}
EXTERNAL_KINDS = frozenset(PROFILE_RELAY_KINDS.values())
ORIGIN_KEY = "_agent_execution"
_SERVER_RESULT_KEY = "server_result_key"
_RESULT_KEY_DOMAIN = "server-originated-relay-result-v1"


def is_bound_payload(payload):
    origin = payload.get(ORIGIN_KEY) if isinstance(payload, dict) else None
    return isinstance(origin, dict) and actor_binding_is_sealed(origin)


def result_binding(task):
    payload = task.get("payload")
    origin = payload.get(ORIGIN_KEY) if isinstance(payload, dict) else None
    if not isinstance(origin, dict):
        return None
    return {
        "task_id": task.get("task_id"),
        **{key: origin.get(key) for key in ("run_id", "step_id", "call_id", "payload_sha256")},
    }


def result_matches(task, result, desktop):
    """Preserve late original receipts without granting any new execution."""
    payload = dict(task.get("payload") or {})
    origin = payload.pop(ORIGIN_KEY, None)
    if not isinstance(origin, dict):
        return ORIGIN_KEY not in (task.get("payload") or {})
    wire_result = dict(result or {})
    supplied_binding = wire_result.pop(ORIGIN_KEY, None)
    return (
        actor_binding_is_sealed(origin)
        and str(task.get("created_by_user_id")) == origin.get("user_id")
        and task.get("created_by_user_id") == desktop.get("mobile_user_id")
        and task.get("relay_id") == origin.get("relay_id")
        and task.get("kind") == origin.get("kind")
        and origin.get("payload_sha256") == canonical_hash(payload)
        and bool(task.get("claimed_at"))
        and supplied_binding == result_binding(task)
        and (
            not payload.get("ref")
            or wire_result.get("ref") == payload["ref"]
            or wire_result == {"e2ee_error": True}
        )
    )


def _server_result_key(wire, private_key, desktop_key):
    from app.application.group_chat.storage import GroupChatRepository

    return (
        GroupChatRepository.message_cipher(require_persistent=True)
        .encrypt(json.dumps([_RESULT_KEY_DOMAIN, wire["ref"], private_key, desktop_key]).encode())
        .decode("ascii")
    )


def same_server_command(original, proposed):
    """Match the sealed approval without comparing newly generated encryption bytes."""
    if not is_bound_payload(original) or not is_bound_payload(proposed):
        return False

    def sealed_identity(payload):
        wire = dict(payload)
        origin = dict(wire.pop(ORIGIN_KEY))
        if not origin.get(_SERVER_RESULT_KEY) or origin.get("payload_sha256") != canonical_hash(
            wire
        ):
            return None
        for key in (_SERVER_RESULT_KEY, "payload_sha256", "proof"):
            origin.pop(key)
        return origin

    identity = sealed_identity(original)
    return identity is not None and identity == sealed_identity(proposed)


def redact_result_key(task):
    """Expose the original execution identity without the recovery record."""
    payload = dict(task.get("payload") or {})
    origin = payload.get(ORIGIN_KEY)
    if not isinstance(origin, dict) or _SERVER_RESULT_KEY not in origin:
        return task
    payload[ORIGIN_KEY] = {key: value for key, value in origin.items() if key != _SERVER_RESULT_KEY}
    return {**task, "payload": payload}


def read_server_result(task):
    """Decode only the server's own requests; phone-originated envelopes stay opaque."""
    from app.application.desktop_relay.e2ee import is_envelope, open_result
    from app.application.group_chat.storage import GroupChatRepository

    payload = task.get("payload") or {}
    origin = payload.get(ORIGIN_KEY) or {}
    wrapped = origin.get(_SERVER_RESULT_KEY)
    result = task.get("result") or {}
    if not wrapped or not is_envelope(result, require_epk=False):
        return None
    owner = task.get("created_by_user_id")
    if not result_matches(task, result, {"mobile_user_id": owner}):
        raise ValueError("server-originated relay result differs from the original task")
    try:
        encoded = GroupChatRepository.message_cipher(require_persistent=True).decrypt(
            wrapped.encode("ascii")
        )
        domain, reference, private_key, desktop_key = json.loads(encoded)
    except InvalidToken as error:
        raise ValueError("server-originated relay result key is unavailable") from error
    if (
        domain != _RESULT_KEY_DOMAIN
        or reference != payload.get("ref")
        or reference != result.get("ref")
    ):
        raise ValueError("server-originated relay result key is bound to another request")
    return open_result(result, private_key, desktop_key)


def mobile_task_result(task):
    """Called only after the mobile route reads the task with the authenticated owner."""
    public = redact_result_key(task)
    try:
        result = read_server_result(task)
    except RECOVERABLE_ERRORS:
        return {
            **public,
            "result": {
                "ok": False,
                "error_code": "relay_result_unavailable",
                "error": "原桌面执行结果暂时无法核对",
            },
        }
    return {**public, "result": result} if result is not None else public


class CanonicalRelayRequired(ValueError):
    """New external-agent work must originate in its approved SQL tool call."""


def _approved_call(context, *, creating=False):
    from app.application.agent_orchestrator.approval_grant import approval_scope_matches
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    run = get_agent_run_repository().get(str(context.get("run_id") or ""))
    step = (
        next((s for s in run.steps if s.step_id == context.get("step_id")), None) if run else None
    )
    call = (
        next((c for c in run.tool_calls if c.call_id == context.get("call_id")), None)
        if run
        else None
    )
    if (
        run is None
        or step is None
        or call is None
        or (step.tool_id, step.action) != ("super_employee", "execute")
        or (call.step_id, call.tool_id, call.action, call.params)
        != (step.step_id, step.tool_id, step.action, step.params)
        or run.status in {"cancelled", "failed"}
        or call.status not in {"running", "completed"}
        or (creating and (step.status != "running" or call.status != "running"))
        or not approval_scope_matches(run, step)
        or actor_tool_denial(
            "super_employee",
            "execute",
            dict(run.metadata.get("runtime_context") or {}),
            step.params,
        )
    ):
        raise CanonicalRelayRequired("外部桌面工具需要原持久任务的有效审批")
    if creating and (
        str(context.get("user_id")) != run.user_id
        or context.get("_actor_authorization")
        != run.metadata.get("runtime_context", {}).get("_actor_authorization")
    ):
        raise CanonicalRelayRequired("桌面派工与当前登录授权不一致")
    return run, step, call


def payload_for_call(params, context):
    """The worker receives only the already-approved operation and transport fields."""
    from app.application.super_employee.canonical import _OPTIONS

    if params["transport"] == "encrypted_relay":
        return copy.deepcopy(params["relay"]["payload"])

    options = {
        key: copy.deepcopy(value) for key, value in params["options"].items() if key in _OPTIONS
    }
    options.update(
        source="mobile_ai_group",
        client_surface="ai_group",
        mode="code",
        employee_id=PROFILE_RELAY_KINDS[params["tool"]].removesuffix(".invoke") + "-super-employee",
        request_id=params["request_id"],
        agent_run_id=context["run_id"],
        agent_step_id=context["step_id"],
        agent_call_id=context["call_id"],
    )
    branch = options.get("branch_context") or options.get("branch")
    return {
        "message": params["message"],
        "context": options,
        **({"branch": branch} if branch else {}),
    }


def bind_payload(*, user_id, relay_id, kind, payload, runtime_context, public_key=""):
    """Seal a transport fingerprint after checking the real persisted approval."""
    from app.application.desktop_relay.e2ee import seal_payload

    run, step, call = _approved_call(runtime_context or {}, creating=True)
    relay = step.params.get("relay") if step.params["transport"] == "encrypted_relay" else None
    if (
        str(user_id) != run.user_id
        or kind != PROFILE_RELAY_KINDS.get(step.params["tool"])
        or payload != payload_for_call(step.params, runtime_context)
        or (relay is not None and relay.get("relay_id") != relay_id)
    ):
        raise CanonicalRelayRequired("桌面派工内容与已审批工具参数不一致")
    wire = copy.deepcopy(payload)
    result_key = ""
    if relay is not None:
        from app.application.desktop_relay.e2ee import is_envelope

        if ORIGIN_KEY in wire or not is_envelope(wire):
            raise CanonicalRelayRequired("桌面原任务必须保留端到端加密")
    elif public_key:
        wire, private_key, _ = seal_payload(wire, public_key)
        result_key = _server_result_key(wire, private_key, public_key)
    client_request_id = (
        relay["client_request_id"] if relay is not None else "agent-call:" + call.call_id
    )
    origin = {
        "domain": "canonical-external-relay-v1",
        "run_id": run.run_id,
        "step_id": step.step_id,
        "call_id": call.call_id,
        "user_id": str(user_id),
        "relay_id": relay_id,
        "kind": kind,
        "params_sha256": canonical_hash(step.params),
        "payload_sha256": canonical_hash(wire),
        "scope": step.params["scope"],
        "workspace_id": step.params.get("workspace_id", ""),
        "request_id": step.params["request_id"],
        "client_request_id": client_request_id,
    }
    if result_key:
        origin[_SERVER_RESULT_KEY] = result_key
    origin["proof"] = _actor_proof(origin)
    return {**wire, ORIGIN_KEY: origin}, client_request_id


def claim_allowed(task):
    """Recheck ownership, live identity, approval and original bytes before a claim."""
    if task.get("kind") not in EXTERNAL_KINDS:
        return True
    from app.domain.shared_services.mobile_relay_tasks import _request_task_id

    payload = dict(task.get("payload") or {})
    origin = payload.pop(ORIGIN_KEY, None)
    if not isinstance(origin, dict):
        return False
    try:
        if (
            origin.get("domain") != "canonical-external-relay-v1"
            or not actor_binding_is_sealed(origin)
            or origin.get("payload_sha256") != canonical_hash(payload)
            or str(task.get("created_by_user_id")) != origin.get("user_id")
            or task.get("relay_id") != origin.get("relay_id")
            or task.get("kind") != origin.get("kind")
            or task.get("task_id")
            != _request_task_id(
                int(origin["user_id"]), origin["relay_id"], origin["client_request_id"]
            )
        ):
            return False
        run, step, _ = _approved_call(origin)
        return (
            run.user_id == origin["user_id"]
            and origin["kind"] == PROFILE_RELAY_KINDS.get(step.params["tool"])
            and origin["params_sha256"] == canonical_hash(step.params)
        )
    except RECOVERABLE_ERRORS:
        return False


from typing import Any


def report(status, code, **evidence) -> dict[str, Any]:
    return {
        "status": status,
        "code": code,
        "checks": [
            {
                "check_id": "external_receipt",
                "source": "super_employee_outbox",
                "status": "passed"
                if status == "verified"
                else "failed"
                if status == "failed"
                else "unavailable",
                "evidence": evidence,
            }
        ],
    }


def observe_remote(service, *, run, step, call, original, receipt) -> dict[str, Any] | None:
    dispatcher = receipt.get("dispatcher")
    if dispatcher not in {"mobile_relay", "para_api"}:
        return None
    task_id = str(receipt.get("task_id") or "")
    if not task_id or receipt.get("accepted") is not True:
        return report(
            "inconclusive", "external_result_pending", request_id=step.params["request_id"]
        )
    if dispatcher == "mobile_relay":
        from app.application.super_employee.relay import ORIGIN_KEY, claim_allowed, result_matches
        from app.domain.shared_services.mobile_relay_service import MobileRelayService

        task = MobileRelayService().get_task(user_id=int(run.user_id), task_id=task_id)
        origin = ((task or {}).get("payload") or {}).get(ORIGIN_KEY) or {}
        if (
            not task
            or task.get("relay_id") != receipt.get("relay_id")
            or (origin.get("run_id"), origin.get("step_id"), origin.get("call_id"))
            != (run.run_id, step.step_id, call.call_id)
            or not claim_allowed(task)
        ):
            return report("inconclusive", "external_relay_identity_unavailable")
        state = str(task.get("status") or "unknown")
        if state not in {"completed", "failed", "cancelled"}:
            return report(
                "inconclusive", "external_result_pending", task_id=task_id, external_status=state
            )
        result = task.get("result") or {}
        if not result_matches(task, result, {"mobile_user_id": int(run.user_id)}):
            return report("inconclusive", "external_relay_result_mismatch")
        try:
            observed = read_server_result(task)
        except RECOVERABLE_ERRORS:
            return report("inconclusive", "external_relay_result_key_unavailable", task_id=task_id)
        if (
            state != "completed"
            or (observed if observed is not None else result).get("ok") is False
            or result.get("e2ee_error")
        ):
            return report("failed", "external_tool_failed", task_id=task_id, external_status=state)
        if not task.get("completed_at"):
            return report("inconclusive", "external_relay_result_unfinished")
        return report(
            "verified",
            "external_relay_receipt_verified",
            task_id=task_id,
            result_sha256=canonical_hash(result),
            origin_sha256=canonical_hash(origin),
            completion_scope="external_tool_receipt",
        )

    from app.application.super_employee.dispatch import _digest

    plan, devices = receipt.get("plan"), receipt.get("devices")
    if (
        not isinstance(plan, list)
        or not plan
        or receipt.get("plan_sha256") != _digest(plan)
        or not isinstance(devices, list)
        or len(plan) != len(devices)
        or any(
            not isinstance(item, dict)
            or not isinstance(device, dict)
            or not device.get("subtask_id")
            or device.get("device_id") != (item.get("body") or {}).get("device_id")
            or not item.get("client_request_id")
            for item, device in zip(plan, devices, strict=True)
        )
    ):
        return report("inconclusive", "external_para_plan_unavailable")
    observed = service.read_dispatch_receipt(
        user_id=int(run.user_id), request_id=step.params["request_id"], task_id=task_id
    )
    dispatch = (observed or {}).get("dispatch") or {}
    if (
        dispatch.get("request_id") != step.params["request_id"]
        or dispatch.get("task_id") != task_id
        or dispatch.get("dispatcher") != "para_api"
        or dispatch.get("devices") != devices
    ):
        return report("inconclusive", "external_para_identity_unavailable")
    state = str(dispatch.get("status") or "unknown")
    if state in {"failed", "cancelled"}:
        return report("failed", "external_tool_failed", task_id=task_id, external_status=state)
    if state != "completed" or dispatch.get("reconciliation_required") is True:
        return report(
            "inconclusive", "external_result_pending", task_id=task_id, external_status=state
        )
    return report(
        "verified",
        "external_para_receipt_verified",
        task_id=task_id,
        plan_sha256=receipt["plan_sha256"],
        devices_sha256=canonical_hash(devices),
        receipt_sha256=canonical_hash(observed),
        completion_scope="external_tool_receipt",
    )


import uuid

from app.application.mobile_relay_ports import RelayTaskConflict
from app.application.super_employee import canonical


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
