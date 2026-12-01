"""Short-lived, action-bound approval grants for Agent Run continuation."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import time
from typing import Any

import jwt
from sqlalchemy.exc import SQLAlchemyError

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep

logger = logging.getLogger(__name__)

_AUDIENCE = "xcagi-agent-approval"
_ISSUER = "xcagi-agent-runtime"
_ALGORITHM = "HS256"
_FALLBACK_SECRET = secrets.token_urlsafe(48)
_EVIDENCE_KEY = "_tool_approval_grants"


class ApprovalGrantError(ValueError):
    pass


class ApprovalGrantStorageError(ApprovalGrantError):
    pass


def _consumption_repository():
    from app.application.agent_orchestrator.approval_consumption_repository import (
        SQLAlchemyApprovalConsumptionRepository,
    )
    from app.db import HostSessionLocal

    return SQLAlchemyApprovalConsumptionRepository(HostSessionLocal)


def _secret() -> str:
    secret = os.environ.get("SECRET_KEY", "").strip()
    if secret:
        return secret
    return _FALLBACK_SECRET


def _approval_digest(value: Any) -> str:
    canonical = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _enterprise_claims(run: AgentRun) -> dict[str, str]:
    """Bind new business-goal approvals to the original complete frozen plan."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    runtime = run.metadata.get("runtime_context") or {}
    plan = run.metadata.get("plan") or {}
    metadata = plan.get("metadata") or {}
    if "enterprise_cognition" not in runtime and "enterprise_cognition" not in metadata:
        return {}
    binding = runtime.get("enterprise_cognition")
    if (
        not isinstance(binding, dict)
        or not binding
        or binding != metadata.get("enterprise_cognition")
    ):
        raise ApprovalGrantError("经营目标审批证据与原计划不匹配")
    try:
        digest = canonical_hash(plan)
        binding_digest = canonical_hash(binding)
    except (TypeError, ValueError) as exc:
        raise ApprovalGrantError("经营目标审批计划无效") from exc
    if not run.metadata.get("plan_sha256") or digest != run.metadata["plan_sha256"]:
        raise ApprovalGrantError("经营目标审批计划摘要不匹配")
    return {"plan_sha256": digest, "enterprise_binding_sha256": binding_digest}


def _params_hash(step: AgentStep) -> str:
    return _approval_digest(dict(step.params or {}))


def _continuation_claims(run: AgentRun, step: AgentStep) -> dict[str, str]:
    """A proposal cannot hide edits to the parameters or the frozen execution plan."""
    output = step.output if isinstance(step.output, dict) else {}
    resume_params = output.get("resume_params")
    if output.get("requires_user_decision") is not True or not isinstance(resume_params, dict):
        return {}
    from app.application.workflow.workflow_types import plan_fingerprint, plan_from_dict

    plan = plan_from_dict(run.metadata.get("plan"))
    node = (
        next((item for item in plan.nodes if item.node_id == step.node_id), None) if plan else None
    )
    if (
        plan is None
        or plan.plan_id != run.plan_id
        or node is None
        or (node.tool_id, node.action, node.params, node.depends_on)
        != (step.tool_id, step.action, step.params, step.depends_on)
        or {**step.params, **resume_params} != step.params
    ):
        raise ApprovalGrantError("续跑参数尚未绑定到当前完整计划")
    return {
        "resume_params_sha256": _approval_digest(resume_params),
        "plan_sha256": plan_fingerprint(plan),
    }


def _development_claims(run: AgentRun, step: AgentStep) -> dict[str, str]:
    from app.application.agent_orchestrator.verification_development import (
        development_approval_scope,
    )

    try:
        scope = development_approval_scope(run, step)
        return {"development_scope_sha256": _approval_digest(scope)} if scope else {}
    except (OSError, ValueError, TypeError) as exc:
        raise ApprovalGrantError("开发审批工作区、文件或测试配置不可核对") from exc


def _scope_claims(run: AgentRun, step: AgentStep) -> dict[str, str]:
    context = dict(run.metadata.get("runtime_context") or {})
    if not isinstance(context.get("_actor_authorization"), dict):
        context["user_id"] = run.user_id
    return execution_scope_claims(context, step.tool_id, step.action)


def authorization_scope_hash(context: dict[str, Any]) -> str:
    from app.domain.workbook_write_contract import WORKBOOK_WRITE_REVIEW
    from app.infrastructure.workspace import workspace_root

    scope = {
        key: context.get(key)
        for key in (
            "user_id",
            "actor_id",
            "tenant_id",
            "mod_id",
            "active_mod_id",
            "employee_id",
            "employee_tool_allowlist",
            "_credential_authorization",
            "mutation_policy",
            "_bulk_preview_scope",
            "_bulk_preview_scopes",
            "workspace_root",
            "workspace_id",
            "workspace_path",
            "service_source",
            "template_base_dir",
            "route_module",
        )
    }
    # The executor always rebinds this field from server configuration. Bind the
    # same effective root, including for old runs with a stale serialized path.
    scope["workspace_root"] = str(workspace_root())
    if WORKBOOK_WRITE_REVIEW in context:
        scope[WORKBOOK_WRITE_REVIEW] = context[WORKBOOK_WRITE_REVIEW]
    preview, previews = scope["_bulk_preview_scope"], scope["_bulk_preview_scopes"]
    if (
        isinstance(preview, dict)
        and isinstance(previews, dict)
        and set(preview) == {"tool", "digest"}
        and preview.get("tool") in previews
        and preview.get("digest") == previews[preview["tool"]]
    ):
        # The executor derives this single-tool view from the approved batch
        # map before its transactional guard rechecks the same authorization.
        scope["_bulk_preview_scope"] = None
    # Session renewal is allowed only for the same identity. The live executor
    # still revalidates the renewed session and its proof before every attempt.
    for name, fields in {
        "_actor_authorization": (
            "user_id",
            "tenant_id",
            "execution_tenant_id",
            "market_authorization",
            "role",
            "tier",
            "mod_id",
        ),
        "_mod_authorization": (
            "user_id",
            "mod_id",
            "account_tenant_id",
            "account_role",
        ),
    }.items():
        binding = context.get(name)
        scope[name] = (
            {key: binding.get(key) for key in fields} if isinstance(binding, dict) else binding
        )
    return _approval_digest(scope)


def execution_scope_claims(context: dict[str, Any], tool_id: str, action: str) -> dict[str, str]:
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    spec = get_tool_action_spec(tool_id, action)
    contract = (
        {
            key: getattr(spec, key)
            for key in (
                "version",
                "owner_mod_id",
                "permission",
                "risk",
                "read_only",
                "idempotent",
                "input_schema",
                "output_schema",
                "retry",
                "timeout_seconds",
                "required_params",
                "availability",
                "policy",
            )
        }
        if spec is not None
        else None
    )
    claims = {
        "authorization_scope_sha256": authorization_scope_hash(context),
        "tool_contract_sha256": _approval_digest(contract),
        "tool_version": spec.version if spec is not None else "",
    }
    if (tool_id, action) == ("kellai", "send"):
        from app.application.kellai_binding_app_service import connection_identity_sha256

        claims["kellai_connection_sha256"] = connection_identity_sha256()
    if tool_id == "kellai":
        from app.application.tools.kellai import connection_scope

        claims["external_authorization_sha256"] = _approval_digest(
            connection_scope(context, action)
        )
    return claims


def approval_receipt_claims(
    run: AgentRun, step: AgentStep, *, claims: dict[str, Any] | None = None
) -> dict[str, str]:
    expected = {
        "params_sha256": _params_hash(step),
        **_enterprise_claims(run),
        **_development_claims(run, step),
    }
    if step.tool_id != "catalog_products_v1":
        expected.update(_scope_claims(run, step))
        expected.update(_continuation_claims(run, step))
    if claims is not None and ("resume_params_sha256" in claims) != (
        "resume_params_sha256" in expected
    ):
        raise ApprovalGrantError("审批后的续跑提案已变化")
    if claims is not None and ("enterprise_binding_sha256" in claims) != (
        "enterprise_binding_sha256" in expected
    ):
        raise ApprovalGrantError("审批后的经营目标绑定已变化")
    if claims is not None and ("development_scope_sha256" in claims) != (
        "development_scope_sha256" in expected
    ):
        raise ApprovalGrantError("审批后的开发验收范围已变化")
    return expected if claims is None else {key: str(claims.get(key) or "") for key in expected}


def approval_scope_matches(run: AgentRun, step: AgentStep) -> bool:
    if step.tool_id == "catalog_products_v1":
        # The catalog validates its consumed original grant in its own transaction.
        return True
    receipt = run.metadata.get("approval_receipt")
    try:
        claims = approval_receipt_claims(run, step)
    except ApprovalGrantError:
        return False
    return (
        isinstance(receipt, dict)
        and ("resume_params_sha256" in receipt) == ("resume_params_sha256" in claims)
        and ("enterprise_binding_sha256" in receipt) == ("enterprise_binding_sha256" in claims)
        and ("development_scope_sha256" in receipt) == ("development_scope_sha256" in claims)
        and all(
            receipt.get(key) == value
            for key, value in {
                "step_id": step.step_id,
                "tool_id": step.tool_id,
                "action": step.action,
                **claims,
            }.items()
        )
    )


def _action_claims(run: AgentRun, step: AgentStep, principal_id: str) -> dict[str, str]:
    """Derive immutable approval identity; this is not live business admission.

    Catalog historical verification deliberately excludes the session row/expiry:
    an authentic grant consumed in time remains evidence after session retirement.
    Current execution and pending reconciliation separately revalidate their actor.
    """
    claims = {
        "typ": "agent_approval",
        "sub": str(principal_id),
        "run_id": run.run_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
        "tool_id": step.tool_id,
        "action": step.action,
        "params_sha256": _params_hash(step),
        **_enterprise_claims(run),
        **_development_claims(run, step),
    }
    if step.tool_id != "catalog_products_v1":
        claims.update(_scope_claims(run, step))
        claims.update(_continuation_claims(run, step))
        return claims
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    spec = get_tool_action_spec(step.tool_id, step.action)
    context = run.metadata.get("runtime_context") or {}
    actor = context.get("_actor_authorization") or {}
    binding = run.metadata.get("catalog_price_binding")
    digest = run.metadata.get("catalog_operation_digest")
    tenant, mod = str(context.get("tenant_id") or ""), str(context.get("mod_id") or "")
    if (
        step.action not in {"append_price", "correct_price"}
        or spec is None
        or not spec.version
        or not isinstance(binding, dict)
        or not binding
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
        or not tenant
        or not mod
        or run.user_id != str(principal_id)
        or actor.get("user_id") != str(principal_id)
        or actor.get("execution_tenant_id") != tenant
        or actor.get("mod_id") != mod
    ):
        raise ApprovalGrantError("目录审批原始操作身份不完整")

    claims.update(
        business_action_id=f"agent:{run.run_id}:{step.step_id}",
        tenant_id=tenant,
        mod_id=mod,
        owner_mod_id=spec.owner_mod_id,
        tool_version=spec.version,
        actor_scope_sha256=_approval_digest(
            {
                key: actor.get(key)
                for key in (
                    "user_id",
                    "tenant_id",
                    "execution_tenant_id",
                    "market_authorization",
                    "role",
                    "tier",
                    "mod_id",
                )
            }
        ),
        source_binding_sha256=_approval_digest(binding),
        operation_digest=digest,
    )
    return claims


def waiting_step(run: AgentRun) -> AgentStep | None:
    return next((step for step in run.steps if step.status == "waiting_user"), None)


def issue_approval_grant(
    run: AgentRun, *, principal_id: str, ttl_seconds: int = 300
) -> dict[str, Any] | None:
    step = waiting_step(run)
    if step is None:
        return None
    now = int(time.time())
    expires_at = now + max(30, min(int(ttl_seconds), 900))
    action_claims = _action_claims(run, step, principal_id)
    claims = {
        "aud": _AUDIENCE,
        "iss": _ISSUER,
        **action_claims,
        "iat": now,
        "exp": expires_at,
        # Stable per principal/action revision: issuing the same approval screen twice
        # must not create two independently consumable grants for one side effect.
        "jti": (
            hashlib.sha256(
                f"{principal_id}:{run.run_id}:{step.step_id}:{_params_hash(step)}".encode()
            ).hexdigest()
            if step.tool_id == "catalog_products_v1"
            else _approval_digest(action_claims)
        ),
    }
    return {
        "grant": jwt.encode(claims, _secret(), algorithm=_ALGORITHM),
        "run_id": run.run_id,
        "step_id": step.step_id,
        "tool_id": step.tool_id,
        "action": step.action,
        "expires_at": expires_at,
    }


def validate_approval_grant(token: str, *, run: AgentRun, principal_id: str) -> dict[str, Any]:
    if not str(token or "").strip():
        raise ApprovalGrantError("缺少 approval_grant")
    try:
        claims = jwt.decode(
            token,
            _secret(),
            algorithms=[_ALGORITHM],
            audience=_AUDIENCE,
            issuer=_ISSUER,
            options={"require": ["exp", "aud", "iss", "sub", "jti"]},
        )
    except jwt.PyJWTError as exc:
        raise ApprovalGrantError("approval_grant 无效或已过期") from exc

    step = waiting_step(run)
    expected = _action_claims(run, step, principal_id) if step else {}
    if (
        step is None
        or ("resume_params_sha256" in claims) != ("resume_params_sha256" in expected)
        or ("enterprise_binding_sha256" in claims) != ("enterprise_binding_sha256" in expected)
        or ("development_scope_sha256" in claims) != ("development_scope_sha256" in expected)
        or any(str(claims.get(key) or "") != value for key, value in expected.items())
    ):
        raise ApprovalGrantError("approval_grant 与当前待审批步骤不匹配")

    return claims


def consume_approval_grant(token: str, *, run: AgentRun, principal_id: str) -> dict[str, Any]:
    claims = validate_approval_grant(token, run=run, principal_id=principal_id)
    jti = str(claims.get("jti") or "")
    try:
        consumed = _consumption_repository().consume(
            jti=jti, run_id=run.run_id, step_id=str(claims["step_id"])
        )
    except (SQLAlchemyError, OSError) as exc:
        logger.exception("approval consumption storage unavailable")
        raise ApprovalGrantStorageError("审批存储暂时不可用，请稍后重试") from exc
    if not consumed:
        raise ApprovalGrantError("approval_grant 已使用")
    return claims


def clear_consumed_approval_grants_for_tests() -> None:
    """Compatibility no-op: durable consumption can only reset via an isolated test DB."""


__all__ = [
    "ApprovalGrantError",
    "ApprovalGrantStorageError",
    "clear_consumed_approval_grants_for_tests",
    "consume_approval_grant",
    "issue_approval_grant",
    "validate_approval_grant",
]
