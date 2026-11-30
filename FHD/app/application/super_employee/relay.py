"""Bind the existing desktop queue to an approved canonical external-tool call."""

from __future__ import annotations

import copy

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


def is_bound_payload(payload):
    origin = payload.get(ORIGIN_KEY) if isinstance(payload, dict) else None
    return isinstance(origin, dict) and actor_binding_is_sealed(origin)


def result_binding(task):
    origin = (task.get("payload") or {}).get(ORIGIN_KEY)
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
        return True  # Legacy receipt readback remains available.
    return (
        actor_binding_is_sealed(origin)
        and str(task.get("created_by_user_id")) == origin.get("user_id")
        and task.get("created_by_user_id") == desktop.get("mobile_user_id")
        and task.get("relay_id") == origin.get("relay_id")
        and task.get("kind") == origin.get("kind")
        and origin.get("payload_sha256") == canonical_hash(payload)
        and bool(task.get("claimed_at"))
        and (result or {}).get(ORIGIN_KEY) == result_binding(task)
        and (not payload.get("ref") or (result or {}).get("ref") == payload["ref"])
    )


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
    if relay is not None:
        from app.application.desktop_relay.e2ee import is_envelope

        if not is_envelope(wire):
            raise CanonicalRelayRequired("桌面原任务必须保留端到端加密")
    elif public_key:
        wire, _, _ = seal_payload(wire, public_key)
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
