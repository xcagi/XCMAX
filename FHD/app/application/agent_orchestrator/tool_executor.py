from __future__ import annotations

import math
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from app.application.agent_orchestrator.param_references import (
    UNRESOLVED_CODE,
    host_reference_params,
    unresolved_placeholders,
)
from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.tool_spec import (
    ToolActionSpecV2,
    execution_tool_identity,
    get_tool_action_spec,
    validate_schema_object,
    validate_tool_call,
    validate_tool_result,
)
from app.application.agent_orchestrator.verification_cognition import (
    normalize_tool_execution_result,
)
from app.application.tool_execution_deadline import (
    invocation_deadline,
    invocation_requires_reconciliation,
)
from app.domain.task_lifecycle.failure_protocol import failure_details, recovery_decision
from app.domain.task_lifecycle.results import (
    execution_result_outcome_unknown,
    execution_result_requires_reconciliation,
    execution_result_wait_reason,
)
from app.utils.operational_errors import (
    BOUNDARY_ERRORS,
    RECOVERABLE_ERRORS,
    operational_failure_category,
)

_SQL_TENANT_SCOPED_TOOL_IDS = frozenset(
    {
        "business_db",
        "customers",
        "sales",
        "reports",
        "inventory",
        "shipment_records",
        "shipment_orders",
        "document_template",
        "purchase",
        # Upload reads and imports restore the original tenant in background runs.
        "excel_analysis",
        "excel_join_compare",
        # 导入会按当前租户写入客户/产品/订单，同样需要恢复租户。
        "import_excel_to_database",
        "elt_import",
        "finance",
        "employee",
    }
)


_PRODUCT_READ_ACTIONS = frozenset({("products", "exists"), ("products", "query")})
_CUSTOMER_READ_ACTIONS = frozenset({("customers", "query")})
_SHIPMENT_READ_ACTIONS = frozenset({("shipment_records", "query"), ("shipment_records", "list")})
_OWNED_READ_ACTIONS = _PRODUCT_READ_ACTIONS | _CUSTOMER_READ_ACTIONS | _SHIPMENT_READ_ACTIONS
_REVIEWED_QUERY_ACTIONS = (
    frozenset({("finance", "ledger_query"), ("inventory", "query_transactions")})
    | _OWNED_READ_ACTIONS
)
_QUERY_IDENTITY_FIELDS = frozenset(
    {
        "tenant_id",
        "user_id",
        "actor_id",
        "mod_id",
        "active_mod_id",
        "_runtime_context",
        "_actor_authorization",
        "_mod_authorization",
        "local_user_id",
        "authenticated_local_user_id",
    }
)


def _query_failure(code: str) -> dict[str, Any]:
    return {
        "success": False,
        "error_code": code,
        "outcome": "unknown",
        "retryable": False,
        "message": "查询未能在已授权数据范围内完成",
    }


def _reviewed_query_tenant(
    spec: ToolActionSpecV2 | None, params: dict[str, Any], context: dict[str, Any]
) -> tuple[int | None, dict[str, Any] | None]:
    """Explicit audited action policies, not a generic read-only authorization lane."""
    from fastapi import HTTPException

    from app.domain.shared_services.auth_service import get_auth_service
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor
    from app.infrastructure.auth.business_scope_gate import check_owned_business_permission

    try:
        actor = _bound_actor(context)
    except AgentModAuthorizationError:
        return None, _query_failure("tool_identity_required")
    if _QUERY_IDENTITY_FIELDS.intersection(params):
        return None, _query_failure("tool_identity_override")
    if spec is None:
        return None, _query_failure("tool_contract_unavailable")
    if (spec.tool_id, spec.action) in _OWNED_READ_ACTIONS or (
        (spec.tool_id, spec.action) == ("business_db", "read")
        and params.get("entity") == "products"
    ):
        try:
            permission = (
                "customer.view"
                if (spec.tool_id, spec.action) in _CUSTOMER_READ_ACTIONS
                else (
                    "shipment.view"
                    if (spec.tool_id, spec.action) in _SHIPMENT_READ_ACTIONS
                    else "product.view"
                )
            )
            tenant = check_owned_business_permission(actor, permission)
            if str(context.get("tenant_id")) != str(tenant):
                return None, _query_failure("tool_scope_unavailable")
        except HTTPException:
            return None, _query_failure("tool_permission_denied")
    elif (spec.tool_id, spec.action) in {
        ("finance", "ledger_query"),
        ("inventory", "query_transactions"),
    }:
        if spec.permission not in get_auth_service().get_user_permissions(actor):
            return None, _query_failure("tool_permission_denied")
    else:
        return None, _query_failure("tool_contract_unavailable")
    # _bound_actor verifies the signed execution tenant. Never choose an ambient
    # or default tenant to turn a hidden/empty result into confirmed absence.
    tenant_text = str(context.get("tenant_id") or "")
    if not tenant_text.isdigit() or int(tenant_text) <= 0:
        return None, _query_failure("tool_scope_unavailable")
    return int(tenant_text), None


@contextmanager
def _inventory_query_mod_base() -> Iterator[None]:
    """Clear ambient Mod selection before applying the original inventory grant."""
    from app.request_active_mod_ctx import reset_request_active_mod_id, set_request_active_mod_id

    token = set_request_active_mod_id("")
    try:
        yield
    finally:
        reset_request_active_mod_id(token)


def _dispatch_reviewed_query(tool_id: str, action: str, params: dict):
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
    from app.application.facades.tools_facade import execute_registered_workflow_tool
    from app.utils.json_safe import json_safe
    from app.utils.operational_errors import INFRA_TRANSIENT

    try:
        result = execute_registered_workflow_tool(tool_id, action, params)
        # Product prices may be Decimal in the service's original response.
        return json_safe(result) if tool_id in {"products", "business_db"} else result
    except (WorkerLeaseLost, TimeoutError, PermissionError):
        # Includes observation/receipt-persistence timeouts. Preserve their owner
        # cancellation and cleanup semantics; never reinterpret them as absence.
        raise
    except INFRA_TRANSIENT:
        return _query_failure("tool_exception")


from contextvars import ContextVar

_catalog_context: ContextVar[tuple[str, str, dict[str, Any]] | None] = ContextVar(
    "controlled_catalog_dispatch", default=None
)


def controlled_tool_context(tool_id, action):
    held = _catalog_context.get()
    return dict(held[2]) if held and held[:2] == (tool_id, action) else None


def _execute_catalog(
    step: AgentStep, params: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    from app.application.agent_orchestrator.business_action_ledger import (
        BusinessActionLedger,
        canonical_hash,
    )
    from app.application.agent_orchestrator.business_write_guard import recheck_worker_claim
    from app.application.agent_orchestrator.catalog_product_edit import (
        existing_action,
        repository,
        source_claim_admission,
        trusted_original,
    )
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
    from app.application.tool_execution_deadline import check_invocation_deadline
    from app.desktop_runtime.database_generation_registry import GenerationObservationError
    from app.infrastructure.tenant_scope import tenant_scope
    from app.mod_sdk.catalog_product_store import (
        execute_catalog_price,
        factory_for,
        verify_catalog_action,
    )

    if _QUERY_IDENTITY_FIELDS.intersection(step.params) or any(
        k.startswith("_catalog") for k in context
    ):
        return _query_failure("catalog_identity_override")
    claim = None
    factory = None
    ledger = BusinessActionLedger(session_factory=repository()._session_factory)
    try:
        if existing_action(params, context):
            # Historical evidence does not require a new worker or permit HOST
            # reconciliation writes. UNKNOWN remains non-replayable.
            return verify_catalog_action(params, context)
        principal, _, _ = trusted_original(params, context, writing=True)
        check_invocation_deadline()
        # Source -> HOST is the effect path's existing lock order. Obtain the
        # source before claiming, so a concurrent reader cannot strand a fresh
        # ledger owner between claim and effect. Only this server write waits.
        factory = factory_for(principal, lock_timeout=5)
        with tenant_scope(int(principal.tenant_id)), factory.guard():
            check_invocation_deadline()
            recheck_worker_claim()
            trusted_original(params, context, writing=True)
            with source_claim_admission(factory, params, context):
                claim, existing = ledger.claim(step.tool_id, step.action, params, context)
            if existing is None:
                held = {
                    **context,
                    "_catalog_claim_owner": claim.owner,
                    "_controlled_params_sha256": canonical_hash(params),
                }
                token = _catalog_context.set((step.tool_id, step.action, held))
                try:
                    execute_catalog_price(params, step.action, source_factory=factory)
                finally:
                    _catalog_context.reset(token)
        # Existing claims still never dispatch; source-independent readback runs
        # after releasing the physical effect lock, not under a recursive lock.
        return verify_catalog_action(params, context, release=existing is None)
    except (WorkerLeaseLost, TimeoutError, PermissionError):
        raise
    except RECOVERABLE_ERRORS + (GenerationObservationError,):
        if claim is not None:
            try:
                ledger.mark_unknown(claim, context)
            except RECOVERABLE_ERRORS:
                pass  # Lost session/claim leaves original durable claim non-replayable.
        return {**_query_failure("catalog_verification_required"), "reconciliation_required": True}
    finally:
        if factory is not None:
            factory.engine.dispose()


def _employee_runtime_gate_denial(
    tool_id: str, action: str, params: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any] | None:
    """Rebuild the original employee gate before a persisted child effect."""
    parent_id = str(context.get("parent_run_id") or "")
    employee_bound = bool(context.get("_employee_gate_contract"))
    if not parent_id and not employee_bound:
        return None
    denied = {
        "success": False,
        "error_code": "employee_gate_denied",
        "retryable": False,
        "execution_status": "not_started",
        "message": "原员工工具或工作空间授权无法恢复，未执行本次操作",
    }
    try:
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository

        repository = get_agent_run_repository()
        parent = repository.get(parent_id) if parent_id else None
        allowed_actions = None
        if employee_bound:
            # Explicit employee plans have no model parent. The persisted
            # canonical run binds the same employee gate for initial dispatch,
            # approval, and recovery; caller context alone cannot opt into it.
            from app.application.agent_orchestrator.business_action_ledger import canonical_hash
            from app.application.employee_runtime.task_continuity import (
                CANONICAL_PROTOCOL,
                SOURCE,
            )

            current = repository.get(str(context.get("run_id") or ""))
            plan = (current.metadata.get("plan") or {}) if current else {}
            binding = plan.get("metadata") or {}
            if binding.get("employee_continuity_protocol") == CANONICAL_PROTOCOL:
                original_step = (
                    next(
                        (
                            item
                            for item in current.steps
                            if item.step_id == context.get("step_id")
                            and item.node_id == context.get("node_id")
                        ),
                        None,
                    )
                    if current
                    else None
                )
                original_call = (
                    validate_tool_call(
                        original_step.tool_id, original_step.action, original_step.params
                    )
                    if original_step is not None
                    else None
                )
                if (
                    current is None
                    or binding.get("source") != SOURCE
                    or current.metadata.get("plan_sha256") != canonical_hash(plan)
                    or binding.get("employee_id") != context.get("employee_id")
                    or binding.get("employee_gate_contract")
                    != context.get("_employee_gate_contract")
                    or original_call is None
                    or not original_call.ok
                    or (
                        original_call.tool_id,
                        original_call.action,
                        original_call.normalized_params
                        or (original_step.params if original_step else {}),
                    )
                    != (tool_id, action, params)
                ):
                    return denied
                parent = current
                allowed_actions = binding.get("runtime_allowed_actions")
        if allowed_actions is None:
            if parent is None or parent.metadata.get("runtime_type") != "xiaox":
                return denied if employee_bound else None
            if not parent.metadata.get("runtime_gate_required"):
                return denied if employee_bound else None
            allowed_actions = parent.metadata.get("runtime_allowed_actions")
        if parent is None:
            return denied
        original = parent.metadata.get("runtime_context") or {}
        if (
            parent.status in {"cancelled", "failed", "completed", "unknown"}
            or any(
                context.get(key) != original.get(key)
                for key in (
                    "user_id",
                    "local_user_id",
                    "tenant_id",
                    "mod_id",
                    "active_mod_id",
                    "_actor_authorization",
                    "_mod_authorization",
                    "workspace_root",
                    "employee_id",
                    "employee_tool_allowlist",
                    "_employee_gate_contract",
                )
            )
            or any(
                original.get(key) is not None and context.get(key) != original.get(key)
                for key in (
                    "session_id",
                    "conversation_id",
                    "_conversation_revision",
                    "workspace_id",
                )
            )
        ):
            return denied
        from app.application.employee_runtime.agent import restore_xiaox_employee_gate

        actions, gate = restore_xiaox_employee_gate(
            str(original.get("employee_id") or ""),
            original,
            input_data=parent.metadata.get("_xiaox_input_data"),
        )
        if actions != allowed_actions:
            return denied
        verdict = gate(tool_id, action, dict(params))
        if not isinstance(verdict, dict) or verdict.get("ok") is not True:
            return denied
    except RECOVERABLE_ERRORS:
        return denied
    return None


def _validate_local_mutation_input(
    tool_id: str, action: str, params: dict[str, Any]
) -> dict[str, Any] | None:
    """Run owned, pure guards before creating a claim or invoking an adapter."""
    if (tool_id, action) == ("business_event", "shipment_create"):
        from app.domain.shipment.shipment_quantities import (
            ShipmentQuantityValidationError,
            validate_shipment_products,
        )

        items = params.get("items") or []
        if not items:
            return {
                "success": False,
                "error_code": "PRODUCTS_REQUIRED",
                "message": "产品列表不能为空",
            }
        try:
            validate_shipment_products(items)
        except ShipmentQuantityValidationError as exc:
            return exc.result()
    if (tool_id, action) == ("customers", "batch_delete"):
        from app.application.customer_deletion import valid_customer_delete_ids

        ids = params.get("ids") or params.get("customer_ids") or []
        if not valid_customer_delete_ids(ids):
            return {"success": False, "message": "ids 须为非空正整数数组", "deleted_count": 0}
    return None


def _pre_dispatch_refusal(result: dict[str, Any]) -> dict[str, Any]:
    """Only host guards before claims/dispatch may attest this original no-effect result."""
    return {
        **result,
        "execution": {"outcome": "not_executed", "committed": False},
    }


class AgentToolExecutor:
    def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
        from app.application.agent_orchestrator.tool_process import execute_isolated

        if str(step.tool_id).startswith("mcp__"):
            from app.application.tools.mcp.registry import browser_server_config

            config = browser_server_config(step.tool_id)
            if config is not None:
                from app.application.agent_orchestrator.browser_tool_process import (
                    execute_browser_isolated,
                )

                return execute_browser_isolated(
                    self, step, runtime_context, deadline_monotonic, config
                )
        if (
            step.tool_id == "dataset_rag"
            and step.action == "rebuild_index"
            and step.params.get("background", True)
        ):
            from app.domain.app_pure.dataset_rag_queue import ensure_host_worker

            ensure_host_worker()
        return execute_isolated(self, step, runtime_context, deadline_monotonic)

    def execute(
        self,
        step: AgentStep,
        *,
        runtime_context: dict[str, Any],
    ) -> dict[str, Any]:
        from app.utils.resilience.rate_limiter import (
            RateLimitBackendError,
            check_rate_limit,
            ensure_rate_limit_backend,
        )

        context_for_limit = runtime_context if isinstance(runtime_context, dict) else {}
        from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY, deny_reason

        blocked = deny_reason(
            context_for_limit.get(CONTEXT_KEY),
            step.tool_id,
            step.action,
            dict(step.params or {}),
            lookup_spec=get_tool_action_spec,
        )
        if blocked:
            # Plan mode is enforced here, not by the model, so no other entry can bypass it.
            return {
                "success": False,
                "error_code": "execution_mode_plan_blocked",
                "retryable": False,
                "execution_status": "not_started",
                "message": blocked,
            }
        tenant = context_for_limit.get("tenant_id") or context_for_limit.get("user_id") or "shared"
        endpoint = f"agent-tool:{step.tool_id}.{step.action}"
        try:
            ensure_rate_limit_backend()
            admission = check_rate_limit(str(tenant), endpoint, max_requests=120, window_seconds=60)
        except RateLimitBackendError:
            return _pre_dispatch_refusal(
                {
                    "success": False,
                    "error_code": "tool_rate_limit_backend_unavailable",
                    "retryable": True,
                    "execution_status": "not_started",
                    "message": "工具限流服务暂不可用，本次操作未执行。",
                }
            )
        if not admission.get("allowed", True):
            return _pre_dispatch_refusal(
                {
                    "success": False,
                    "error_code": "tool_rate_limited",
                    "retryable": True,
                    "execution_status": "not_started",
                    "retry_after": max(1, int(admission.get("retry_after") or 60)),
                    "message": "该工具调用过于频繁，请稍后再试。",
                }
            )
        from app.application.facades.tools_facade import execute_registered_workflow_tool

        raw_params = dict(step.params or {})
        client_identity = bool(_QUERY_IDENTITY_FIELDS.intersection(raw_params))
        params = dict(raw_params)
        deadline = (runtime_context or {}).get("deadline_monotonic")
        if isinstance(deadline, (int, float)) and time.monotonic() > float(deadline):
            return {
                "success": False,
                "error_code": "tool_timeout_unknown",
                "outcome": "unknown",
                "retryable": False,
                "execution_status": "timeout",
                "message": "工具超时，业务结果未知；必须核对原调用，不可自动重试",
            }
        if (runtime_context or {}).get("cancel_requested") is True:
            return {
                "success": False,
                "error_code": "tool_cancelled",
                "retryable": False,
                "execution_status": "cancelled",
                "message": "工具调用已取消",
            }
        spec = get_tool_action_spec(step.tool_id, step.action)
        schema_properties: set[str] = set()
        if spec is not None and isinstance(spec.input_schema, dict):
            raw_properties = spec.input_schema.get("properties")
            if isinstance(raw_properties, dict):
                schema_properties = {str(key) for key in raw_properties}
        for control_key in (
            "skip_approval",
            "auto_approve",
            "approved",
            "permission",
            "permissions",
            "system_prompt",
            "employee_tool_allowlist",
            "_actor_authorization",
            "tenant_id",
            "user_id",
        ):
            # Dataset tools declare tenant_id as a scoped business field.
            # Identity fields that are not in the tool schema stay stripped.
            if control_key in {"tenant_id", "user_id"} and control_key in schema_properties:
                continue
            params.pop(control_key, None)
        context = dict(runtime_context or {})
        required = (
            set((spec.input_schema or {}).get("required") or []) if spec is not None else set()
        )
        if "user_id" in required and context.get("user_id") not in (None, ""):
            params["user_id"] = str(context["user_id"])
        if "tenant_id" in required and context.get("tenant_id") not in (None, ""):
            params["tenant_id"] = context["tenant_id"]
        leftover = unresolved_placeholders(
            host_reference_params(step.tool_id, step.action, params)[0]
        )
        if leftover:
            return {
                "success": False,
                "error_code": UNRESOLVED_CODE,
                "message": "参数包含未解析的占位符，已拒绝执行：" + "、".join(leftover)[:200],
                "tool_id": step.tool_id,
                "action": step.action,
            }
        validation = validate_tool_call(step.tool_id, step.action, params)
        if not validation.ok:
            return _pre_dispatch_refusal(
                {
                    "success": False,
                    "error_code": validation.error_code,
                    "message": validation.message,
                    "tool_id": validation.tool_id,
                    "action": validation.action,
                }
            )
        if validation.normalized_params is not None:
            params = validation.normalized_params
        expected_schema = context.get("tool_schema_digest")
        if expected_schema is not None:
            from app.application.capability_catalog import authorized_tool_specs

            action_key = (validation.tool_id, validation.action)
            authorized_spec = (
                authorized_tool_specs(
                    context,
                    include_aiopen=True,
                    specs={action_key: validation.spec} if validation.spec is not None else {},
                ).get(action_key)
                if "_actor_authorization" in context
                else validation.spec
            )
            if authorized_spec is None or expected_schema != authorized_spec.schema_digest:
                return _pre_dispatch_refusal(
                    {
                        "success": False,
                        "error_code": "schema_changed",
                        "execution_status": "not_started",
                        "retryable": False,
                        "message": "原调用发现的工具契约已变化，本次未执行，请重新读取契约。",
                    }
                )
            valid, message = validate_schema_object(authorized_spec.input_schema, params)
            if not valid:
                return _pre_dispatch_refusal(
                    {
                        "success": False,
                        "error_code": "schema_validation_failed",
                        "execution_status": "not_started",
                        "message": message,
                    }
                )
        if validation.spec is not None and validation.spec.availability == "aiopen":
            from app.application.aiopen.agent_bridge import supports_aiopen_step

            # Only the bound screen bridge exists in this worker. Other AIOPEN
            # catalog actions still require their separate authorized entry.
            if validation.tool_id != "aiopen" or not supports_aiopen_step(validation.action):
                return {
                    "success": False,
                    "error_code": "tool_entry_unsupported",
                    "execution_status": "not_started",
                    "retryable": False,
                    "message": "此工具需通过已授权的 AIOPEN 入口执行",
                }
        guard_policy = str((runtime_context or {}).get("mutation_policy") or "")
        guard_action = validation.action or step.action
        call_read_only = bool(validation.spec and validation.spec.is_read_only_call(params))
        if not call_read_only:
            if guard_policy in {"block", "model_only"} or (
                guard_policy == "allow_once"
                and (validation.tool_id, guard_action)
                not in {("customers", "batch_delete"), ("products", "batch_delete")}
            ):
                return {
                    "success": False,
                    "error_code": "mutation_blocked",
                    "message": "当前轮次未授权该写入。",
                }
        from app.application.agent_orchestrator.tool_permission import (
            actor_tool_denial,
            approval_execution_denial,
        )

        denied = actor_tool_denial(
            validation.tool_id,
            validation.action or step.action,
            dict(runtime_context or {}),
            params,
        )
        if denied is not None:
            return denied
        approval_denied = approval_execution_denial(
            validation.tool_id,
            validation.action or step.action,
            dict(runtime_context or {}),
            managed_write=not call_read_only,
        )
        if approval_denied is not None:
            return approval_denied
        from app.application.agent_orchestrator.verification_development import (
            development_action,
            development_preflight,
        )

        if (validation.tool_id, validation.action) == (
            "employee",
            "execute",
        ) and development_action(params)[1]:
            runtime_context, development_denied = development_preflight(
                step, dict(runtime_context or {})
            )
            if development_denied is not None:
                return _pre_dispatch_refusal(development_denied)
        employee_denied = _employee_runtime_gate_denial(
            validation.tool_id, validation.action or step.action, params, context
        )
        if employee_denied is not None:
            return employee_denied
        refusal = _validate_local_mutation_input(validation.tool_id, guard_action, params)
        if refusal is not None:
            return _pre_dispatch_refusal(refusal)
        if validation.tool_id == "catalog_products_v1":
            return _execute_catalog(step, params, dict(runtime_context or {}))
        business_db_read = (validation.tool_id, validation.action) == (
            "business_db",
            "read",
        )
        reviewed_query = (
            validation.tool_id,
            validation.action,
        ) in _REVIEWED_QUERY_ACTIONS or (business_db_read and params.get("entity") == "products")
        if reviewed_query and client_identity:
            return _query_failure("tool_identity_override")
        query_tenant = None
        if reviewed_query:
            query_tenant, denied = _reviewed_query_tenant(
                validation.spec, params, dict(runtime_context or {})
            )
            if denied is not None:
                return denied
        params["_runtime_context"] = dict(runtime_context or {})
        from app.application.agent_orchestrator.business_write_guard import owns_elt_step

        if not owns_elt_step(params["_runtime_context"]):
            params["_runtime_context"].pop("durable_elt_batch", None)
        if (
            validation.tool_id,
            validation.action,
        ) in _OWNED_READ_ACTIONS or business_db_read:
            for hint in ("service_source", "route_module"):
                params["_runtime_context"].pop(hint, None)
        action = validation.action or step.action
        runtime_tenant_raw = params["_runtime_context"].get("tenant_id")
        runtime_tenant_id: int | None = query_tenant
        if (
            execution_tool_identity(step.tool_id, action, params)[0] in _SQL_TENANT_SCOPED_TOOL_IDS
            or (validation.tool_id, action) == ("products", "batch_delete")
        ) and runtime_tenant_raw not in (None, ""):
            try:
                if isinstance(runtime_tenant_raw, bool) or not str(runtime_tenant_raw).isdigit():
                    raise ValueError
                runtime_tenant_id = int(runtime_tenant_raw)
                if runtime_tenant_id <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return {
                    "success": False,
                    "error_code": "invalid_tenant_context",
                    "message": "任务租户上下文无效，已拒绝执行工具",
                    "tool_id": validation.tool_id,
                    "action": action,
                }

        from app.application.agent_orchestrator.elt_checkpoint_recovery import (
            EltCheckpointWorkerExited,
        )
        from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
        from app.infrastructure.auth.agent_mod_scope import (
            AgentModAuthorizationError,
            agent_mod_execution_scope,
        )
        from app.infrastructure.tenant_scope import owned_tenant_scope

        result: Any = None
        idem_key = ""
        try:
            # Restore authenticated SQL tenant scope outside HTTP; dataset tools
            # retain their opaque tenant keys without integer coercion.
            scope = (
                owned_tenant_scope(runtime_tenant_id)
                if runtime_tenant_id is not None
                else nullcontext()
            )
            with (
                (
                    _inventory_query_mod_base()
                    if (validation.tool_id, action) == ("inventory", "query_transactions")
                    else nullcontext()
                ),
                agent_mod_execution_scope(params["_runtime_context"].get("_mod_authorization")),
                scope,
            ):
                if validation.tool_id == "document_template":
                    from app.application.template_mutation_receipt import template_execution_denial

                    denied_template = template_execution_denial(step, params["_runtime_context"])
                    if denied_template is not None:
                        return denied_template
                from app.application.agent_orchestrator.tool_permission import (
                    _fingerprint,
                    begin_idempotent_replay,
                    finish_idempotent_replay,
                )

                context_key = str(params["_runtime_context"].get("idempotency_key") or "").strip()
                client_key = str(params.get("idempotency_key") or "").strip()
                if (
                    not (context_key or client_key)
                    and validation.spec is not None
                    and not call_read_only
                ):
                    return _pre_dispatch_refusal(
                        {
                            "success": False,
                            "error_code": "task_identity_required",
                            "execution_status": "not_started",
                            "retryable": False,
                            "message": "写操作缺少稳定的业务调用标识，本次未执行。",
                        }
                    )
                idem_key, replay = (
                    begin_idempotent_replay(
                        params["_runtime_context"], validation.tool_id, action, params
                    )
                    if (validation.tool_id, action) != ("conversation_history", "read")
                    and (
                        client_key
                        or context_key
                        or (validation.spec is not None and validation.spec.idempotent)
                    )
                    else ("", None)
                )
                if replay is not None:
                    return replay
                from app.application.customer_creation_receipt import customer_creation_claim

                receipt_scope = (
                    customer_creation_claim(
                        idem_key, _fingerprint(params), str(runtime_tenant_id or "")
                    )
                    if idem_key and (validation.tool_id, action) == ("customers", "create")
                    else nullcontext()
                )
                if (
                    idem_key
                    and validation.tool_id == "document_template"
                    and action in {"create", "update", "delete"}
                ):
                    from app.application.template_mutation_receipt import template_mutation_claim

                    receipt_scope = template_mutation_claim(
                        idem_key, _fingerprint(params), params["_runtime_context"], action
                    )
                try:
                    from app.application.tools.surface_authority import surface_invocation_scope
                    from app.infrastructure.llm.model_admission import model_rate_limit_scope

                    with (
                        receipt_scope,
                        model_rate_limit_scope(params["_runtime_context"]),
                        surface_invocation_scope(
                            validation.tool_id,
                            action,
                            {
                                key: value
                                for key, value in params.items()
                                if key != "_runtime_context"
                            },
                            params["_runtime_context"],
                        ),
                    ):
                        guarded_batch = (validation.tool_id, action) in {
                            ("customers", "batch_delete"),
                            ("products", "batch_delete"),
                        } and params["_runtime_context"].get("mutation_policy") == "allow_once"
                        if guarded_batch:
                            from app.application.workflow.guarded_batch_delete import (
                                execute_guarded_batch_delete,
                            )

                            scopes = params["_runtime_context"].get("_bulk_preview_scopes")
                            digest = (
                                scopes.get(validation.tool_id) if isinstance(scopes, dict) else None
                            )
                            if not isinstance(digest, str) or not digest:
                                return {
                                    "success": False,
                                    "error_code": "preview_required",
                                    "message": "删除范围未确认，请重新预览。",
                                }
                            params["_runtime_context"]["_bulk_preview_scope"] = {
                                "tool": validation.tool_id,
                                "digest": digest,
                            }
                            from app.application.agent_orchestrator.task_dispatcher import (
                                note_open_effect,
                            )

                            note_open_effect(str(context.get("run_id") or ""), step.step_id)
                            result = execute_guarded_batch_delete(
                                tool_id=validation.tool_id, action=action, params=params
                            )
                        else:
                            if not call_read_only:
                                from app.application.agent_orchestrator.task_dispatcher import (
                                    note_open_effect,
                                )

                                # An idempotent contract does not prove a different
                                # worker can see this node's local tool receipt.
                                note_open_effect(str(context.get("run_id") or ""), step.step_id)
                            result = (
                                _dispatch_reviewed_query(step.tool_id, action, params)
                                if reviewed_query
                                else execute_registered_workflow_tool(step.tool_id, action, params)
                            )
                except (WorkerLeaseLost, EltCheckpointWorkerExited, TimeoutError):
                    raise
                except RECOVERABLE_ERRORS as exc:
                    failure = failure_details(
                        exc,
                        read_only=call_read_only,
                        uncertain=invocation_requires_reconciliation(),
                    )
                    category = operational_failure_category(exc)
                    if failure["retryable"] and category != "transient":
                        failure.update(retryable=False, recovery_action="stop")
                    result = {
                        "success": False,
                        "error_code": "tool_unavailable"
                        if failure["retryable"]
                        else "tool_exception",
                        "message": "工具执行失败",
                        "exception_type": type(exc).__name__,
                        "failure_category": "unknown_side_effects"
                        if failure["reconciliation_required"]
                        else category,
                        "recovery_strategy": "reconcile"
                        if failure["reconciliation_required"]
                        else "retry"
                        if failure["retryable"]
                        else "stop",
                        **failure,
                    }
                    if failure["retryable"]:
                        from app.utils.resilience.retry import retry_after_seconds

                        headers = getattr(getattr(exc, "response", None), "headers", {})
                        if (delay := retry_after_seconds(headers.get("retry-after"))) is not None:
                            result["retry_after_seconds"] = delay
                    if isinstance(exc, PermissionError):
                        if idem_key:
                            finish_idempotent_replay(idem_key, result)
                        raise
                except BOUNDARY_ERRORS as exc:
                    # Preserve the same failure in the durable claim before the
                    # task boundary logs the programming error. A read failure
                    # must not leave a contradictory unknown write receipt.
                    result = {
                        "success": False,
                        "error_code": "tool_exception",
                        "error_type": type(exc).__name__,
                        "message": "工具执行失败",
                        **failure_details(
                            exc,
                            read_only=call_read_only,
                            uncertain=invocation_requires_reconciliation(),
                        ),
                    }
                    if idem_key:
                        finish_idempotent_replay(idem_key, result)
                    raise
                finally:
                    if idem_key and not isinstance(result, dict):
                        finish_idempotent_replay(
                            idem_key,
                            {
                                "success": False,
                                "error_code": "tool_execution_interrupted",
                                "outcome": "unknown",
                                "retryable": False,
                                "reconciliation_required": True,
                            },
                        )
        except AgentModAuthorizationError as exc:
            return {
                "success": False,
                "error_code": "mod_authorization_invalid",
                "message": str(exc),
                "tool_id": validation.tool_id,
                "action": action,
            }
        if not isinstance(result, dict):
            return {
                "success": False,
                "error_code": "tool_result_not_object",
                "message": "工具返回值必须是 object",
                "tool_id": validation.tool_id,
                "action": action,
                "raw_result_type": type(result).__name__,
                "outcome": "unknown",
                "retryable": False,
                "reconciliation_required": True,
            }
        from app.application.agent_orchestrator.tool_permission import (
            classify_http_status,
            finish_idempotent_replay,
            reject_empty_business_result,
        )

        status_code = result.get("status_code", result.get("http_status"))
        try:
            status_value = int(status_code) if status_code not in (None, "") else 0
        except (TypeError, ValueError):
            status_value = 0
        if status_value >= 400:
            refused_retry = result.get("retryable") is False
            result = {**result, **classify_http_status(status_value)}
            if refused_retry:
                result["retryable"] = False
            result.update(recovery_decision(result))
        empty = reject_empty_business_result(
            result,
            action="read" if call_read_only else action,
        )
        if empty is not None:
            result = {**empty, "outcome": "unknown", "reconciliation_required": True}

        output_validation = validate_tool_result(validation.tool_id, action, result)
        if not output_validation.ok:
            # A completed read with an invalid response is a contract failure.
            # Mutations and any pre-existing uncertainty must retain their claim.
            requires_reconciliation = (
                not call_read_only
                or invocation_requires_reconciliation()
                or execution_result_outcome_unknown(result, include_execution=True)
                or execution_result_requires_reconciliation(result)
                or result.get("outcome_unknown") is True
                or str(result.get("execution_status") or "").lower()
                in {"unknown", "timeout", "timed_out", "interrupted"}
                or "unknown" in str(result.get("error_code") or "").lower()
            )
            result = {
                "success": False,
                "error_code": output_validation.error_code,
                "message": output_validation.message,
                "tool_id": output_validation.tool_id,
                "action": output_validation.action,
                "raw_success": result.get("success"),
                "raw_message": result.get("message") or result.get("error"),
                "raw_error_code": result.get("error_code"),
                "output_keys": sorted(str(key) for key in result.keys()),
            }
            if requires_reconciliation:
                result.update(outcome="unknown", retryable=False, reconciliation_required=True)
        # Settle the durable receipt with the same trusted uncertainty as the
        # outer deadline wrapper. A schema-valid employee "success" cannot erase
        # a lost HTTP response and leave a successful cached receipt behind.
        # After entering a mutating handler, failure alone is not proof of no
        # effect (adapters may have caught an exception after commit). Genuine
        # pre-dispatch validation/authorization refusals returned before claim.
        from app.application.agent_orchestrator.result_verification import pending_execution_receipt

        result = normalize_tool_execution_result(step, result, dict(runtime_context or {}))
        # The common normalizer preserves a successful plan only after reading
        # its original host admission; do not repeat that authority query here.
        admitted_child = (step.tool_id, step.action) == (
            "enterprise_cognition",
            "plan",
        ) and result.get("success") is True
        result_unknown = (
            execution_result_outcome_unknown(result, include_execution=True)
            or "unknown" in str(result.get("error_code") or "").lower()
        )
        acknowledged_pending = not result_unknown and (
            pending_execution_receipt(result, include_blocked=True)
            or bool(execution_result_wait_reason(result))
        )
        if (
            invocation_requires_reconciliation()
            or result_unknown
            or (
                not admitted_child
                and not acknowledged_pending
                and (
                    execution_result_requires_reconciliation(result)
                    or (result.get("success") is not True and not call_read_only)
                )
            )
        ):
            result = {
                **result,
                "success": False,
                "outcome": "unknown",
                "retryable": False,
                "reconciliation_required": True,
            }
        if "recovery_action" in result:
            result.update(recovery_decision(result))
        if idem_key:
            finish_idempotent_replay(idem_key, result)
        return cast("dict[str, Any]", result)


def _normalize_timely_tool_receipt(
    step: AgentStep, result: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    normalized_result = normalize_tool_execution_result(step, result, context)
    if (
        step.tool_id == "business_db"
        and step.action == "write"
        and normalized_result.get("success") is True
        and isinstance(step.params.get("payload"), dict)
    ):
        from app.domain.shared_services.tools_workflow_common import (
            _remember_business_db_target,
        )

        _remember_business_db_target(
            context,
            str(step.params.get("entity") or ""),
            str(step.params.get("operation") or "create"),
            normalized_result,
        )
    return normalized_result


def execute_with_tool_deadline(
    executor: Any, step: AgentStep, *, runtime_context: dict[str, Any], timeout_seconds: float
) -> dict[str, Any]:
    """Propagate deadlines; workers restore scopes, strict custom adapters must be bounded."""
    timeout = float(timeout_seconds)
    if not math.isfinite(timeout) or timeout <= 0:
        return {"success": False, "error_code": "invalid_tool_timeout", "retryable": False}
    from app.application.tool_execution_deadline import remaining_invocation_seconds

    started = time.monotonic()
    ceiling = started + remaining_invocation_seconds(math.inf)
    for repair in step.repair_history:
        if repair.get("source") != "tool_spec.automatic_retry":
            continue
        value = repair.get("deadline_at")
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
        ):
            return {
                "success": False,
                "error_code": "invalid_tool_retry_deadline",
                "retryable": False,
            }
        ceiling = min(ceiling, started + value - time.time())
    deadline = min(started + timeout, ceiling)
    if deadline <= started:
        return {
            "success": False,
            "error_code": "tool_deadline_expired",
            "execution_status": "not_started",
            "outcome": "not_started",
            "retryable": False,
        }
    timeout = deadline - started
    from app.application.agent_orchestrator.tool_timeouts import uses_elt_file_deadlines

    file_deadlines = isinstance(executor, AgentToolExecutor) and uses_elt_file_deadlines(
        step.tool_id, step.action, step.params or {}
    )
    context = dict(runtime_context)
    context.update(
        {
            "timeout_seconds": timeout,
            "deadline_monotonic": deadline,
            "deadline_utc": (datetime.now(UTC) + timedelta(seconds=timeout)).isoformat(),
        }
    )
    bounded = getattr(executor, "execute_with_deadline", None)
    required = os.environ.get("XCAGI_AGENT_TOOL_HARD_TIMEOUT_REQUIRED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if required and not callable(bounded):
        return {
            "success": False,
            "error_code": "tool_deadline_unsupported",
            "retryable": False,
            "message": "工具缺少可取消/隔离的有界执行适配器，已拒绝执行",
        }
    result: Any = None
    from app.application.agent_orchestrator.elt_checkpoint_recovery import EltCheckpointWorkerExited
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        agent_mod_execution_scope,
    )

    completed_in_time = dispatched = False
    invocation = None
    from app.utils.resilience.rate_limiter import (
        ToolCircuitOpenError,
        ToolConcurrencyLimitError,
        tool_execution_slot,
    )

    # Refuse an already revoked host binding before opening a write effect,
    # reserving an execution slot, or spawning a worker. The child rechecks;
    # a later refusal cannot erase an effect opened by this attempt.
    try:
        with agent_mod_execution_scope(context.get("_mod_authorization")):
            pass
    except AgentModAuthorizationError as exc:
        return {
            "success": False,
            "error_code": "mod_authorization_invalid",
            "message": str(exc),
            "execution_status": "not_started",
            "retryable": False,
            "tool_id": step.tool_id,
            "action": step.action,
        }

    try:
        tenant_id = (
            runtime_context.get("tenant_id")
            or runtime_context.get("local_user_id")
            or runtime_context.get("actor_id")
            or "shared"
        )
        with tool_execution_slot(
            f"{step.tool_id}.{step.action}", tenant_id=str(tenant_id)
        ) as record_result:
            with invocation_deadline(ceiling if file_deadlines else deadline) as invocation:
                if time.monotonic() >= deadline:
                    return {
                        "success": False,
                        "error_code": "tool_deadline_expired",
                        "execution_status": "not_started",
                        "outcome": "not_started",
                        "retryable": False,
                    }
                spec = get_tool_action_spec(step.tool_id, step.action)
                if not step.idempotent or (
                    type(executor) is not AgentToolExecutor
                    and (spec is None or not spec.is_read_only_call(step.params or {}))
                ):
                    from app.application.agent_orchestrator.task_dispatcher import note_open_effect

                    note_open_effect(str(context.get("run_id") or ""), step.step_id)
                dispatched = True
                result = (
                    bounded(step, runtime_context=context, deadline_monotonic=deadline)
                    if callable(bounded)
                    else executor.execute(step, runtime_context=context)
                )
                completed_in_time = time.monotonic() <= (ceiling if file_deadlines else deadline)
            record_result(
                normalize_tool_execution_result(step, result, context)
                if isinstance(result, dict)
                else result
            )
    except TimeoutError as exc:
        if not dispatched:
            return {
                "success": False,
                "error_code": "tool_admission_timeout",
                **failure_details(exc, read_only=False, dispatched=False),
            }
    except ToolConcurrencyLimitError:
        return {
            "success": False,
            "error_code": "tool_concurrency_limited",
            "retryable": True,
            "execution_status": "not_started",
            "message": "工具并发已达上限，本次操作尚未开始，请稍后重试。",
        }
    except ToolCircuitOpenError as exc:
        return {
            "success": False,
            "error_code": "tool_circuit_open",
            "retryable": True,
            "retry_after": exc.retry_after,
            "execution_status": "not_started",
            "message": "该工具暂时不可用，本次操作尚未开始，请稍后重试。",
        }
    except (WorkerLeaseLost, EltCheckpointWorkerExited):
        raise
    except BOUNDARY_ERRORS as exc:
        if not dispatched:
            return {
                "success": False,
                "error_code": "tool_exception",
                "error_type": type(exc).__name__,
                "message": "工具执行失败",
                **failure_details(exc, read_only=False, dispatched=False),
            }
        if invocation is None or not invocation.uncertain:
            raise
        completed_in_time = file_deadlines or time.monotonic() <= deadline
        result = {
            "error_code": "tool_exception_after_unknown_io",
            "exception_type": type(exc).__name__,
        }
    else:
        if (
            completed_in_time
            and isinstance(result, dict)
            and not invocation.uncertain
            and result.get("error_code") not in ("tool_worker_exited", "tool_worker_incomplete")
        ):
            # These query refusals deliberately use an unknown outcome without
            # opening a business effect. Other explicit uncertainty keeps the
            # original receipt at the top level and must never permit retry.
            refusal = result.get("error_code") in (
                "tool_identity_required",
                "tool_identity_override",
                "tool_permission_denied",
                "tool_contract_unavailable",
                "tool_scope_unavailable",
                "catalog_identity_override",
            )
            evidence = {**result, "outcome": None} if refusal else result
            if execution_result_outcome_unknown(evidence, include_execution=True):
                return {
                    **result,
                    "success": False,
                    "outcome": "unknown",
                    "retryable": False,
                    "reconciliation_required": True,
                }
            return _normalize_timely_tool_receipt(step, result, context)
    uncertain_io = list(invocation.uncertain) if invocation is not None else []
    worker_exited = isinstance(result, dict) and result.get("error_code") == "tool_worker_exited"
    timed_out = not completed_in_time or any(
        marker.get("kind") == "http_timeout" for marker in uncertain_io
    )
    return {
        "success": False,
        "error_code": (
            "tool_worker_exited"
            if worker_exited
            else "tool_timeout_unknown"
            if timed_out
            else "tool_result_unknown"
        ),
        "reconciliation_evidence": result if isinstance(result, dict) else {},
        "io_reconciliation": uncertain_io,
        "outcome": "unknown",
        "retryable": False,
        "reconciliation_required": True,
        "message": (
            "工具进程已退出且未返回最终回执，请核对原任务的业务结果，勿重复提交。"
            if worker_exited
            else "工具超时，业务结果未知；必须核对原调用，不可自动重试"
            if timed_out
            else "工具已返回，但业务结果尚未确认；请核对原调用，不可自动重试"
        ),
    }
