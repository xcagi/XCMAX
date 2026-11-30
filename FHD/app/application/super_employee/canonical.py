"""Submit one external tool attempt to the existing SQL AgentRun execution path."""

from __future__ import annotations

import copy
import hashlib
import hmac
import os
import time
import uuid
from typing import Any

from app.domain.app_pure.execution_scope import (
    CONTEXT_TOKEN_KEY,
    FACTORY_TOKEN_ENV,
    CapabilityGrant,
    factory_context,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

_CONTEXT_FIELDS = (
    "user_id",
    "actor_id",
    "tenant_id",
    "local_user_id",
    "_actor_authorization",
    "_mod_authorization",
    "_credential_authorization",
    "employee_tool_allowlist",
    "_employee_gate_contract",
    "mod_id",
    "active_mod_id",
    "conversation_id",
    "session_id",
    "turn_id",
    "_conversation_revision",
    "parent_run_id",
    "parent_task_id",
    "root_run_id",
    "root_task_id",
    "run_id",
    "step_id",
    "node_id",
    "idempotency_key",
    "workspace_root",
    "workspace_path",
    "workspace_id",
    "worktree_path",
    "cwd",
    "workspace_isolation",
    "workspace",
)
_OPTIONS = (
    "mode",
    "source",
    "client_surface",
    "target_devices",
    "device_scope",
    "branch",
    "branch_context",
    "repo_url",
    "para_tier",
    "tier",
    "escalate",
    "max_devices",
    "force_cli_direct",
    "workspace_root",
    "group_id",
    "group_name",
    "work_order_id",
    "original_task",
    "assigned_task",
    "assignment_focus",
)


_STREAM_FLUSH_SECONDS = 0.25
_STREAM_EVENT_CHARS = 4096
_STREAM_MAX_CHARS = 64 * 1024
_STREAM_MAX_EVENTS = 128
_STREAM_BATCH_EVENTS = 16


def _failure(code: str, message: str) -> dict[str, Any]:
    return {
        "success": False,
        "error_code": code,
        "message": message,
        "execution_state": "not_started",
        "execution_started": False,
        "retryable": False,
    }


def execution_denial(
    context: dict[str, Any], params: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Keep the original live administrator-session boundary, including revocation."""
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor
    from app.infrastructure.auth.mobile_session import ADMIN_ACCOUNT_KINDS, ADMIN_ROLES

    try:
        actor = _bound_actor(context)
    except (AgentModAuthorizationError,) + RECOVERABLE_ERRORS:
        return _failure("super_employee_identity_required", "外部工具需要当前登录会话的可信授权")
    market = context["_actor_authorization"].get("market_authorization") or {}
    if (
        str(actor.role) not in ADMIN_ROLES
        or market.get("account_kind") not in ADMIN_ACCOUNT_KINDS
        or market.get("impersonating_owner_id") is not None
    ):
        return _failure("super_employee_admin_required", "超级员工仅当前管理端管理员会话可调用")
    if params and params.get("scope") == "factory":
        token = str(os.environ.get(FACTORY_TOKEN_ENV) or "").strip()
        fingerprint = str(params.get("capability_fingerprint") or "")
        if not token or not hmac.compare_digest(
            fingerprint, hashlib.sha256(token.encode()).hexdigest()
        ):
            return _failure("factory_capability_changed", "原工厂执行能力已失效，请重新授权")
    return None


def external_service(tool: str):
    from app.application.super_employee.profiles import (
        CLAUDE_PROFILE,
        CODEX_PROFILE,
        CURSOR_PROFILE,
        TRAE_PROFILE,
    )
    from app.application.super_employee_service import SuperEmployeeService

    profiles = {
        profile.tool_name: profile
        for profile in (CODEX_PROFILE, CLAUDE_PROFILE, CURSOR_PROFILE, TRAE_PROFILE)
    }
    return SuperEmployeeService(profiles[tool])


def external_task_id(user_id, tool, request_id, relay=None) -> str:
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    identity = (
        [str(user_id), "encrypted_relay", relay["relay_id"], relay["client_request_id"]]
        if relay is not None
        else [str(user_id), tool, request_id]
    )
    return "external_" + canonical_hash(identity)[:32]


def submit(
    service,
    *,
    user_id: int,
    message: str,
    context: dict[str, Any] | None = None,
    stream: bool = False,
    encrypted_relay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.approval_grant import issue_approval_grant
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    raw = dict(context or {})
    denied = execution_denial(raw)
    if denied is not None:
        return denied
    if str(raw.get("user_id")) != str(user_id):
        return _failure("super_employee_actor_mismatch", "工具请求与登录账号不一致")
    text = str(message or "").strip()
    if not text:
        raise ValueError("message 不能为空")
    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return _failure("durable_storage_required", "外部工具执行需要持久任务存储")
    request_id = str(raw.get("request_id") or "").strip()
    if not request_id:
        turn = str(raw.get("turn_id") or raw.get("idempotency_key") or "")
        request_id = hashlib.sha256(turn.encode()).hexdigest() if turn else uuid.uuid4().hex
    grant = CapabilityGrant.resolve(raw)
    params = {
        "tool": service._p.tool_name,
        "message": text,
        "request_id": request_id,
        "scope": grant.scope.value,
        "workspace_id": grant.workspace_id or "",
        "transport": "encrypted_relay"
        if encrypted_relay is not None
        else "cli_stream"
        if stream
        else "dispatch",
        "options": {key: copy.deepcopy(raw[key]) for key in _OPTIONS if raw.get(key) is not None},
    }
    if encrypted_relay is not None:
        params["relay"] = copy.deepcopy(encrypted_relay)
    if grant.is_factory:
        params["capability_fingerprint"] = hashlib.sha256(
            str(raw[CONTEXT_TOKEN_KEY]).strip().encode()
        ).hexdigest()
    trusted = {key: copy.deepcopy(raw[key]) for key in _CONTEXT_FIELDS if key in raw}
    task_id = external_task_id(user_id, service._p.tool_name, request_id, encrypted_relay)
    trusted.update(task_id=task_id, source="super_employee", employee_id=service._p.employee_id)
    plan = PlanGraph(
        plan_id=task_id,
        intent=text,
        nodes=[
            WorkflowNode(
                node_id="external",
                tool_id="super_employee",
                action="execute",
                params=params,
                risk="high",
                idempotent=False,
            )
        ],
    )
    # Reuse the existing per-request lock. The sole effect remains a core tool step.
    with service._messages.dispatch_lock(user_id, request_id):
        task = repository.get_task(
            user_id=str(user_id), task_id=task_id, tenant_id=str(trusted.get("tenant_id") or "")
        )
        previous = repository.get(task.active_run_id) if task else None
        if previous is not None and len(previous.steps) == 1:
            # Delivery transport changes cannot replace the original external operation.
            params["transport"] = previous.steps[0].params.get("transport")
        if previous is not None and (
            len(previous.steps) != 1 or previous.steps[0].params != params
        ):
            return _failure("execution_idempotency_conflict", "原请求已绑定其他任务参数")
        run = AgentOrchestrator(repository=repository).start_run_from_plan(
            user_id=str(user_id),
            message=text,
            plan=plan,
            runtime_context=trusted,
        )
    from app.application.agent_orchestrator.task_context import task_context_of

    task_id = task_context_of(run)["task_id"]
    output = run.steps[0].output if run.steps else {}
    result = copy.deepcopy(output.get("external_receipt") or {})
    state = {"waiting_user": "waiting_approval"}.get(run.status, run.status)
    if state == "blocked" and output.get("execution_state") in {"queued", "accepted", "running"}:
        state = "queued"
    note = (
        "外部工具任务等待审批，尚未执行。"
        if state == "waiting_approval"
        else str(run.error or "外部工具任务已登记，请查看原执行回执。")
    )
    if not result and state in {"blocked", "failed"}:
        result.update(
            error_code=str(output.get("error_code") or "external_execution_blocked"), message=note
        )
    result.setdefault("employee", {"id": service._p.employee_id, "name": service._p.employee_name})
    result.setdefault("assistant_message", {"body": note, "status": state})
    result.setdefault("dispatch", {"request_id": request_id, "accepted": False, "status": state})
    if state == "completed" and result["dispatch"].get("status") != "completed":
        result["execution_receipt"] = copy.deepcopy(output)
        result["dispatch"] = {**result["dispatch"], "status": "completed"}
        result["assistant_message"] = {
            "body": "原外部工具执行回执已核验完成。",
            "status": "completed",
        }
        result["verification"] = copy.deepcopy(run.metadata.get("verification") or {})
    result.update(
        run_id=run.run_id,
        agent_run_id=run.run_id,
        task_id=task_id,
        agent_status=run.status,
        execution_state=state,
        state_dimensions=run_state_dimensions(run),
        success=run.status == "completed",
        retryable=False,
    )
    result["dispatch"].update(agent_run_id=run.run_id, run_id=run.run_id, agent_task_id=task_id)
    if state == "waiting_approval":
        result.update(
            pending_approval=True,
            requires_approval=True,
            approval=issue_approval_grant(run, principal_id=str(user_id)),
        )
    return result


def execute(action: str, params: dict[str, Any], context: dict[str, Any]):
    """Default registered handler; only the original approved core step may dispatch."""
    from app.application.agent_orchestrator.approval_grant import (
        approval_scope_matches,
        authorization_scope_hash,
    )
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository

    denied = execution_denial(context, params)
    if denied is not None:
        return denied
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
        action != "execute"
        or run is None
        or step is None
        or call is None
        or call.step_id != step.step_id
        or call.params != params
        or call.status != "running"
        or (step.tool_id, step.action, step.params) != ("super_employee", action, params)
        or str(run.user_id) != str(context.get("user_id"))
        or step.status != "running"
        or not approval_scope_matches(run, step)
        or authorization_scope_hash(context)
        != authorization_scope_hash(dict(run.metadata.get("runtime_context") or {}))
    ):
        return _failure("super_employee_approval_required", "外部工具需要原持久任务的有效审批")
    native = {
        key: copy.deepcopy(value) for key, value in params["options"].items() if key in _OPTIONS
    }
    conversation_id = (run.metadata.get("runtime_context") or {}).get("conversation_id")
    if conversation_id is not None:
        native["conversation_id"] = copy.deepcopy(conversation_id)
    native.update(
        request_id=params["request_id"],
        agent_run_id=run.run_id,
        agent_step_id=step.step_id,
        agent_call_id=call.call_id,
    )
    if params["scope"] == "factory":
        native = factory_context(workspace_id=params["workspace_id"], base=native)
    service = external_service(params["tool"])
    result = _relay_receipt(service, int(run.user_id), params, native, context)
    if result is not None:
        pass
    elif params["transport"] == "cli_stream":
        result = _stream_receipt(service, int(run.user_id), params["message"], native)
    else:
        result = service._invoke_native(
            user_id=int(run.user_id), message=params["message"], context=native
        )
    receipt = dict(result.get("dispatch") or {})
    state = str(receipt.get("status") or "unknown")
    completed = state == "completed" and result.get("success") is not False
    return {
        **{
            key: result[key]
            for key in (
                "error_code",
                "partial_text",
                "outcome",
                "workspace",
                "workspace_preserved",
                "reconciliation_required",
            )
            if key in result
        },
        "success": completed,
        "execution_state": "queued" if state == "accepted" else state,
        **({"retryable": False} if not completed else {}),
        "request_id": params["request_id"],
        "completion_scope": "external_tool_receipt",
        "external_receipt": result,
    }


def _relay_receipt(service, user_id: int, params: dict, native: dict, context: dict):
    encrypted = params["transport"] == "encrypted_relay"
    if not encrypted and (
        native.get("source") != "mobile_ai_group" or native.get("mode") == "chat"
    ):
        return None
    from app.application.group_chat.employee_transport import EmployeeTransport
    from app.application.group_chat.protocols import EmployeeProviders
    from app.application.super_employee.common import _utc_now
    from app.application.super_employee.relay import PROFILE_RELAY_KINDS, payload_for_call

    providers = EmployeeProviders(
        relay=EmployeeTransport.mobile_relay_service,
        super_employee=EmployeeTransport.super_employee_service,
    )
    adapter = EmployeeTransport(providers, lambda **kwargs: None)
    authority = {key: copy.deepcopy(context[key]) for key in _CONTEXT_FIELDS if key in context}
    authority.update(
        run_id=context["run_id"], step_id=context["step_id"], call_id=context["call_id"]
    )
    receipt: dict[str, Any] | None
    if encrypted:
        relay = params["relay"]
        task = adapter.providers.relay().create_task(
            user_id=user_id,
            relay_id=relay["relay_id"],
            kind=PROFILE_RELAY_KINDS[params["tool"]],
            payload=relay["payload"],
            runtime_context={**authority, "user_id": str(user_id)},
        )
        receipt = {
            "success": bool(task),
            "status": str((task or {}).get("status") or "blocked"),
            "dispatcher": "mobile_relay",
            "relay_id": relay["relay_id"],
            "task_id": str((task or {}).get("task_id") or ""),
            "summary": "已提交原加密任务，等待桌面执行回执。"
            if task
            else "原桌面绑定已失效，未派工。",
        }
    else:
        receipt = adapter.create_super_employee_relay_task(
            employee_id=service._p.employee_id,
            task=params["message"],
            user_id=user_id,
            input_data={
                **native,
                "_runtime_context": authority,
                "_relay_payload": payload_for_call(params, context),
            },
        )
    if receipt is None:
        return None
    service._grant = CapabilityGrant.resolve(native)
    request = service._build_dispatch_request(
        request_id=native["request_id"],
        created_at=_utc_now(),
        user_id=user_id,
        message=params["message"],
        context=native,
    )
    dispatch = service._dispatching._persist_receipt(
        request,
        {**receipt, "accepted": receipt.get("success") is True},
    )
    return {
        "dispatch": dispatch,
        "assistant_message": {
            "body": str(receipt.get("summary") or ""),
            "status": dispatch["status"],
        },
        "relay_receipt": receipt,
    }


def _stream_receipt(service, user_id: int, message: str, context: dict[str, Any]):
    import asyncio

    from app.application.super_employee.cli import CliExecutionError
    from app.application.super_employee.common import _utc_now

    observations_complete = True

    async def terminal():
        from contextlib import aclosing, suppress

        nonlocal observations_complete
        last = None
        sequence, characters = 1, 0
        pending = []
        next_flush = 0.0

        async def flush():
            nonlocal observations_complete, sequence, next_flush
            if not pending:
                return
            await asyncio.sleep(max(0, next_flush - time.monotonic()))
            observations_complete = (
                _record_stream_events(user_id, service._p.tool_name, context, pending, sequence)
                and observations_complete
            )
            sequence += len(pending)
            pending.clear()
            next_flush = time.monotonic() + _STREAM_FLUSH_SECONDS

        stream = service._invoke_native_stream(user_id=user_id, message=message, context=context)
        read = None
        async with aclosing(stream):
            try:
                # Drain through EOF after done/error so the producer runs its cleanup.
                # Keep one awaited read; timed waits flush bounded observations.
                # Direct CLI idle/hard limits belong to CliExecutor.run_cli_streaming.
                while True:
                    if read is None:
                        read = asyncio.create_task(anext(stream))
                    if pending:
                        ready, _ = await asyncio.wait(
                            {read}, timeout=max(0, next_flush - time.monotonic())
                        )
                        if not ready:
                            await flush()
                            continue
                    try:
                        event = await read
                    except StopAsyncIteration:
                        break
                    read = None
                    if event.get("type") in {"done", "error"}:
                        last = event
                        continue
                    if event.get("type") not in {"token", "status"} or not isinstance(
                        event.get("text"), str
                    ):
                        continue
                    text = event["text"][: _STREAM_MAX_CHARS - characters]
                    observations_complete &= text == event["text"]
                    characters += len(text)
                    while text:
                        if (
                            pending
                            and event["type"] == pending[-1]["type"] == "token"
                            and len(pending[-1]["text"]) < _STREAM_EVENT_CHARS
                        ):
                            size = _STREAM_EVENT_CHARS - len(pending[-1]["text"])
                            pending[-1]["text"] += text[:size]
                            text = text[size:]
                        elif sequence + len(pending) <= _STREAM_MAX_EVENTS:
                            pending.append(
                                {"type": event["type"], "text": text[:_STREAM_EVENT_CHARS]}
                            )
                            text = text[_STREAM_EVENT_CHARS:]
                        else:
                            observations_complete = False
                            break
                        if len(pending) == _STREAM_BATCH_EVENTS:
                            await flush()
            finally:
                if read is not None and not read.done():
                    read.cancel()
                    with suppress(asyncio.CancelledError):
                        await read
                await flush()
        return last

    event = asyncio.run(terminal())
    result = (event or {}).get("result") or {}
    if isinstance(result, dict) and result.get("dispatch"):
        return {**result, "stream_events_complete": observations_complete}
    failure = None
    if not event or event.get("type") != "done":
        failure = CliExecutionError(service._p.display_tool, "exit_unknown")
        if event:
            failure.receipt.update({key: value for key, value in event.items() if key != "type"})
    created = _utc_now()
    request = service._build_dispatch_request(
        request_id=context["request_id"],
        created_at=created,
        user_id=user_id,
        message=message,
        context=context,
    )
    user_message = service._message_row(
        user_id=user_id,
        role="user",
        body=message,
        created_at=created,
        request_id=context["request_id"],
        status="sent",
    )
    result = service._local_reply_result(
        user_message,
        body=str(result.get("response") or ""),
        dispatcher=str(result.get("dispatcher") or "cli_stream"),
        failure=failure,
        dispatch_request=request,
    )
    return {**result, "stream_events_complete": observations_complete}


def _record_stream_events(
    user_id: int, tool: str, context: dict, events: list[dict], sequence: int
) -> bool:
    """Append bounded original-call observations; a missed batch never replays a tool."""
    from app.application.agent_orchestrator.approval_grant import approval_scope_matches
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository

    run_id = str(context.get("agent_run_id") or "")
    step_id = str(context.get("agent_step_id") or "")
    call_id = str(context.get("agent_call_id") or "")
    request_id = str(context.get("request_id") or "")
    if (
        not 0 < len(events) <= _STREAM_BATCH_EVENTS
        or sequence < 1
        or sequence + len(events) - 1 > _STREAM_MAX_EVENTS
        or any(
            event.get("type") not in {"token", "status"}
            or not isinstance(event.get("text"), str)
            or len(event["text"]) > _STREAM_EVENT_CHARS
            for event in events
        )
    ):
        return False
    observations = [
        (
            "evt_" + canonical_hash([run_id, call_id, index])[:32],
            f"tool.external.{event['type']}",
            {
                "step_id": step_id,
                "call_id": call_id,
                "request_id": request_id,
                "tool": tool,
                "sequence": index,
                "text": event["text"],
            },
        )
        for index, event in enumerate(events, start=sequence)
    ]
    try:
        repository = get_agent_run_repository()
        for _ in range(4):
            previous = repository.get(run_id)
            if previous is None or previous.user_id != str(user_id):
                return False
            step = next((s for s in previous.steps if s.step_id == step_id), None)
            call = next((c for c in previous.tool_calls if c.call_id == call_id), None)
            if (
                step is None
                or call is None
                or call.step_id != step_id
                or (step.tool_id, step.action) != ("super_employee", "execute")
                or (call.tool_id, call.action) != (step.tool_id, step.action)
                or call.params != step.params
                or step.params.get("tool") != tool
                or step.params.get("request_id") != request_id
                or not approval_scope_matches(previous, step)
            ):
                return False
            existing = {row.event_id: row for row in previous.events}
            additions = []
            for event_id, kind, data in observations:
                row = existing.get(event_id)
                if row is None:
                    additions.append((event_id, kind, data))
                elif row.event_type != kind or row.data != data:
                    return False
            if not additions:
                return True
            if call.status != "running" or step.status != "running":
                return False
            candidate = copy.deepcopy(previous)
            for event_id, kind, data in additions:
                candidate.add_event(kind, data=data)
                candidate.events[-1].event_id = event_id
            if repository.save_if_unchanged(candidate, previous):
                return True
    except RECOVERABLE_ERRORS:
        # The terminal native receipt still records the known execution result.
        # Its separate stream_events_complete flag exposes a lost observation.
        return False
    return False


def verify_receipt(*, run, step, call, output, context) -> dict[str, Any]:
    """Read the existing outbox; never re-run a CLI, re-dispatch, or promote an ACK."""
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.super_employee.readback import observe_remote, report

    if (
        execution_denial(context, step.params) is not None
        or run.user_id != str(context.get("user_id"))
        or call.step_id != step.step_id
        or call.params != step.params
        or context.get("run_id") != run.run_id
        or context.get("step_id") != step.step_id
        or authorization_scope_hash(dict(run.metadata.get("runtime_context") or {}))
        != authorization_scope_hash(context)
    ):
        return report("inconclusive", "external_receipt_scope_unavailable")
    try:
        service = external_service(step.params["tool"])
        original = service._messages.read_dispatch_request(
            int(run.user_id), step.params["request_id"]
        )
        stored = (original or {}).get("dispatch_receipt") or {}
        native = output.get("external_receipt") or {}
        receipt = dict(native.get("dispatch") or {})
        # File storage adds its location to the public projection, not the receipt.
        receipt.pop("outbox_path", None)
        bound = (original or {}).get("raw_context") or {}
        if (
            not original
            or original.get("user_id") != int(run.user_id)
            or original.get("employee_id") != service._p.employee_id
            or original.get("request_id") != step.params["request_id"]
            or original.get("task") != step.params["message"]
            or bound.get("agent_run_id") != run.run_id
            or bound.get("agent_step_id") != step.step_id
            or bound.get("agent_call_id") != call.call_id
            or any(
                receipt.get(key) != stored.get(key)
                for key in (
                    "request_id",
                    "dispatcher",
                    "task_id",
                    "relay_id",
                    "api_url",
                    "plan",
                    "plan_sha256",
                    "devices",
                )
            )
        ):
            return report("inconclusive", "external_receipt_unavailable")
        remote = observe_remote(
            service, run=run, step=step, call=call, original=original, receipt=stored
        )
        if remote is not None:
            return remote
        if stored.get("status") != "completed":
            return report(
                "inconclusive",
                "external_result_pending",
                request_id=step.params["request_id"],
                external_status=stored.get("status"),
                business_completed=False,
            )
        if any(receipt.get(key) != value for key, value in stored.items()):
            return report("inconclusive", "external_receipt_changed")
        return report(
            "verified",
            "external_receipt_verified",
            request_id=step.params["request_id"],
            receipt_sha256=canonical_hash(stored),
            completion_scope="external_tool_receipt",
        )
    except RECOVERABLE_ERRORS:
        return report("inconclusive", "external_receipt_unavailable")
