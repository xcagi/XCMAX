"""Agent run API for plan, execution, and state inspection."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import Body, Depends, Query
from fastapi.responses import JSONResponse

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.approval_grant import (
    ApprovalGrantError,
    ApprovalGrantStorageError,
    consume_approval_grant,
)
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.catalog_product_edit import create_edit, original
from app.application.agent_orchestrator.clarification import ClarificationAnswerError
from app.application.agent_orchestrator.run_control import run_operation_lock
from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import get_agent_run_repository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.runtime_context import RuntimeContextOwnershipError
from app.application.agent_orchestrator.task_dispatcher import notify_agent_task_dispatcher
from app.application.agent_orchestrator.task_execution_repository import (
    get_task_execution_repository,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.worker_repository import task_state_snapshot
from app.domain.shared_services.conversation_service import ConversationRevisionError
from app.fastapi_routes.domains.agent.artifact_routes import (
    download_agent_artifact as download_agent_artifact,
)
from app.fastapi_routes.domains.agent.event_routes import (
    list_agent_run_events as list_agent_run_events,
)
from app.fastapi_routes.domains.agent.event_routes import (
    stream_agent_run_events as stream_agent_run_events,
)
from app.fastapi_routes.domains.agent.route_support import (
    PUBLIC_APPROVAL_ERROR as _PUBLIC_APPROVAL_ERROR,
)
from app.fastapi_routes.domains.agent.route_support import (
    authenticated_runtime_context,
    project_execution_failure,
)
from app.fastapi_routes.domains.agent.route_support import (
    enqueue_run as _enqueue_run,
)
from app.fastapi_routes.domains.agent.route_support import (
    internal_error_response as _internal_error_response,
)
from app.fastapi_routes.domains.agent.route_support import (
    owned_run as _owned_run,
)
from app.fastapi_routes.domains.agent.route_support import (
    public_run_dict as _public_run_dict,
)
from app.fastapi_routes.domains.agent.route_support import (
    run_reference_response as _run_reference_response,
)
from app.fastapi_routes.domains.agent.route_support import (
    run_response as _run_response,
)
from app.fastapi_routes.domains.agent.route_support import (
    success as _success,
)
from app.fastapi_routes.domains.agent.route_support import (
    sync_execution_terminal_state as _sync_execution_terminal_state,
)
from app.fastapi_routes.domains.agent.task_routes import router as task_router
from app.infrastructure.auth.agent_principal import AgentPrincipal, require_agent_principal
from app.mod_sdk.catalog_product_store import read_products, reconcile_operation, verify_operation
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

# Keep task and run endpoints on one concrete router. FastAPI 0.138+ represents
# nested ``include_router`` calls as ``_IncludedRouter`` objects; nesting here
# made the task endpoints invisible to the repository's one-level route
# registration/golden-snapshot boundary even though direct TestClient calls
# could still traverse them.
router = task_router


# Owned catalog edits share the authenticated agent run router; no ERP fallback.
def _catalog_unavailable():
    return JSONResponse(
        {
            "success": False,
            "outcome": "unknown",
            "retryable": False,
            "reconciliation_required": True,
            "message": "原目录、价格或操作不可核验；未重放修改，请核对原操作",
        },
        status_code=409,
    )


@router.get("/api/elt/owned-mixed-v1/products")
def list_catalog_products(
    keyword: str = Query(default="", max_length=100),
    principal: AgentPrincipal = Depends(require_agent_principal),
):
    try:
        return {"success": True, **read_products(principal, keyword=keyword)}
    except RECOVERABLE_ERRORS:
        return _catalog_unavailable()


@router.get("/api/elt/owned-mixed-v1/products/edits/{operation_id}")
def lookup_catalog_edit(
    operation_id: str, principal: AgentPrincipal = Depends(require_agent_principal)
):
    try:
        run, claim, status = original(principal, operation_id)
        # Revalidate current mixed scope and barrier even when only returning a run.
        read_products(
            principal,
            product_id=claim["params"]["product_id"],
            operation_key=claim["operation_key"],
        )
        return {
            **_run_response(run, principal=principal),
            "operation": {
                "state": status,
                "operation_id": operation_id,
                "run_id": run.run_id,
                "request_digest": claim["request_digest"],
            },
        }
    except RECOVERABLE_ERRORS:
        return _catalog_unavailable()


@router.get("/api/elt/owned-mixed-v1/products/edits/{operation_id}/verification")
def verify_catalog_edit(
    operation_id: str, principal: AgentPrincipal = Depends(require_agent_principal)
):
    try:
        return _success(verify_operation(principal, operation_id))
    except RECOVERABLE_ERRORS:
        return _catalog_unavailable()


@router.post("/api/elt/owned-mixed-v1/products/edits/{operation_id}/reconciliation")
def reconcile_catalog_edit(
    operation_id: str,
    body: dict = Body(...),
    principal: AgentPrincipal = Depends(require_agent_principal),
):
    try:
        if body != {"confirmed": True} or body.get("confirmed") is not True:
            raise ValueError("explicit original-operation reconciliation confirmation required")
        # Same original owner and current full WRITE grants; verify existing
        # source evidence only. This never dispatches or retries a source effect.
        return _success(reconcile_operation(principal, operation_id))
    except RECOVERABLE_ERRORS:
        return _catalog_unavailable()


@router.get("/api/elt/owned-mixed-v1/products/{product_id}")
def get_catalog_product(
    product_id: int, principal: AgentPrincipal = Depends(require_agent_principal)
):
    try:
        return _success(read_products(principal, product_id=product_id))
    except RECOVERABLE_ERRORS:
        return _catalog_unavailable()


@router.post("/api/elt/owned-mixed-v1/products/{product_id}/edits")
def post_catalog_edit(
    product_id: int,
    body: dict = Body(...),
    principal: AgentPrincipal = Depends(require_agent_principal),
):
    try:
        run = create_edit(principal, product_id, body)
        return JSONResponse(_run_response(run, principal=principal), status_code=202)
    except RECOVERABLE_ERRORS:
        return _catalog_unavailable()


@router.post("/api/agent/runs", response_model=None)
def create_agent_run(
    body: dict[str, Any] = Body(default_factory=dict),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    data = body or {}
    message = str(data.get("message") or "").strip()
    if not message:
        return JSONResponse(
            {"success": False, "message": "message 不能为空"},
            status_code=400,
        )

    runtime_context_raw = data.get("runtime_context", {})
    if not isinstance(runtime_context_raw, dict):
        return JSONResponse(
            {"success": False, "message": "runtime_context 必须是对象"},
            status_code=400,
        )
    auto_execute = data.get("auto_execute", True)
    request_id = data.get("request_id", runtime_context_raw.get("turn_id"))
    if request_id is None:
        request_id = f"agent_{uuid.uuid4().hex}"
    if (
        type(auto_execute) is not bool
        or not isinstance(request_id, str)
        or not request_id.strip()
        or len(request_id) > 160
    ):
        return JSONResponse(
            {"success": False, "message": "auto_execute 或 request_id 格式无效"},
            status_code=400,
        )
    runtime_context = authenticated_runtime_context(runtime_context_raw, principal)
    runtime_context["turn_id"] = request_id

    try:
        from app.application.agent_runtime.gateway import run_runtime_task
        from app.application.ai_chat.dialogue_memory import (
            attach_execution_mode,
            bind_chat_turn_context,
        )
        from app.infrastructure.auth.agent_mod_scope import agent_mod_execution_scope

        # The onboarding/chat task client supplies a conversation reference,
        # never a trusted history version. Bind that version under this actor.
        runtime_context.pop("_conversation_revision", None)
        with agent_mod_execution_scope(principal.mod_authorization):
            bind_chat_turn_context(message, runtime_context)
            attach_execution_mode(runtime_context)

        result = run_runtime_task(
            task=message,
            system_prompt=(
                "你是 XCMAX 企业任务助手。按宿主冻结的目标通过受控工具执行；"
                "权限、审批、幂等和执行证据由宿主管理。缺少信息时请求补充。"
                "等待审批时保留原任务，只根据真实回执描述结果。"
            ),
            runtime_context=runtime_context,
            input_data={
                key: runtime_context[key]
                for key in ("attachment_upload_ids", "file_context", "file_analysis")
                if key in runtime_context
            }
            or None,
            completion_mode="auto",
            start_paused=not auto_execute,
            start_queued=auto_execute,
        )
        run_id = str(result.get("run_id") or "")
        run = get_agent_run_repository().get(run_id) if run_id else None
        if run is None:
            return JSONResponse(
                {
                    "success": False,
                    "message": result.get("error") or "任务未能创建",
                    "error_code": result.get("error_code") or result.get("exit_status"),
                    "runtime_result": result,
                },
                status_code=409,
            )
        # Read the same durable parent through the normal public ownership and
        # redaction boundary. Explicit tool tasks keep their existing graph lane.
        run, error = _owned_run(AgentOrchestrator(), run_id, principal)
        if error is not None:
            return error
        response = _run_response(run, principal=principal)
        response["runtime_result"] = result
        state = result.get("execution_state")
        status_code = (
            202
            if state in {"queued", "running", "waiting_user", "waiting_approval"}
            else 200
            if result.get("ok") or state == "paused"
            else 409
        )
        return JSONResponse(response, status_code=status_code)
    except PermissionError:
        return JSONResponse({"success": False, "message": "无权访问该会话"}, status_code=403)
    except ConversationRevisionError:
        return JSONResponse(
            {"success": False, "message": "会话已变更或删除，请重新打开会话后提交"}, status_code=409
        )
    except RECOVERABLE_ERRORS:
        return _internal_error_response("create agent run")


@router.get("/api/agent/runs", response_model=None)
def list_agent_runs(
    limit: int = Query(default=50, ge=1, le=200),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    try:
        # Public callers can only enumerate their own runs. Cross-user admin search should
        # use a separately permissioned admin route, not a caller-controlled query string.
        with task_state_snapshot(get_agent_run_repository(), get_task_execution_repository()) as (
            repository,
            queue,
        ):
            runs = repository.list_recent(
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                limit=limit,
                mod_id=str((principal.mod_authorization or {}).get("mod_id") or ""),
            )
            executions = queue.list_for_run_ids([run.run_id for run in runs])
            return _success(
                [
                    _public_run_dict(
                        project_execution_failure(run, executions.get(run.run_id)),
                        read_run=repository.get,
                    )
                    for run in runs
                ],
                count=len(runs),
            )
    except RECOVERABLE_ERRORS:
        return _internal_error_response("list agent runs")


@router.post("/api/agent/runs/observed-tool", response_model=None)
def record_observed_tool_run(
    body: dict[str, Any] = Body(default_factory=dict),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    """Record a completed low-risk desktop fast path in the durable task ledger."""
    data = body or {}
    message = str(data.get("message") or "").strip()
    tool_id = str(data.get("tool_id") or "").strip()
    action = str(data.get("action") or "").strip()
    params = data.get("params") or {}
    output = data.get("output") or {}
    runtime_context_raw = data.get("runtime_context") or {}
    if not message or not isinstance(params, dict) or not isinstance(output, dict):
        return JSONResponse(
            {"success": False, "message": "message、params 与 output 格式无效"},
            status_code=400,
        )
    if not isinstance(runtime_context_raw, dict):
        return JSONResponse(
            {"success": False, "message": "runtime_context 必须是对象"},
            status_code=400,
        )
    runtime_context = authenticated_runtime_context(runtime_context_raw, principal)

    from app.application.agent_orchestrator.observed_tool_trace import (
        create_observed_tool_trace_run,
    )
    from app.application.agent_orchestrator.tool_spec import validate_tool_call

    validation = validate_tool_call(tool_id, action, params)
    spec = validation.spec
    if not validation.ok or spec is None or spec.risk != "low" or not spec.idempotent:
        return JSONResponse(
            {"success": False, "message": "只允许记录已注册的低风险幂等工具"},
            status_code=400,
        )

    try:
        run = create_observed_tool_trace_run(
            spec=spec,
            user_id=principal.user_id,
            message=message,
            params=params,
            output=output,
            response=str(data.get("response") or output.get("message") or ""),
            runtime_context=runtime_context,
            source=str(data.get("source") or "desktop_fast_path"),
        )
        return _run_reference_response(run)
    except RECOVERABLE_ERRORS:
        return _internal_error_response("record observed tool run")


@router.get("/api/agent/runs/{run_id}", response_model=None)
def get_agent_run(
    run_id: str,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    try:
        orchestrator = AgentOrchestrator()
        run, error = _owned_run(orchestrator, run_id, principal)
        if error is not None:
            return error
        return _run_response(run, principal=principal, read_run=orchestrator.get_run)
    except RECOVERABLE_ERRORS:
        return _internal_error_response("get agent run")


@router.get("/api/agent/runs/{run_id}/verification", response_model=None)
def get_agent_run_verification(
    run_id: str,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    from app.application.agent_orchestrator.verification_recovery import (
        verification_report,
    )

    try:
        run, error = _owned_run(AgentOrchestrator(), run_id, principal)
        if error is not None:
            return error
        assert run is not None
        return _success({"run_id": run.run_id, "verification": verification_report(run)})
    except RECOVERABLE_ERRORS:
        return _internal_error_response("get agent verification")


@router.post("/api/agent/runs/{run_id}/verify", response_model=None)
def verify_agent_run(
    run_id: str,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    from app.application.agent_orchestrator.verification_recovery import (
        reverify_run,
        verification_can_finalize,
        verification_report,
    )

    with run_operation_lock(run_id):
        orchestrator = AgentOrchestrator()
        run, error = _owned_run(orchestrator, run_id, principal)
        if error is not None:
            return error
        try:
            run = reverify_run(
                get_agent_run_repository(),
                run_id,
                runtime_context=authenticated_runtime_context({}, principal),
            )
            if run is None:
                return JSONResponse(
                    {"success": False, "message": "原任务已不存在"}, status_code=404
                )
            report = verification_report(run)
            if verification_can_finalize(run):
                # All original actions already have receipts. The normal queue
                # advances the original graph, skipping them, and settles its
                # existing task state; verification never dispatches a new effect.
                run = orchestrator.retry_run(
                    run_id,
                    requested_by=principal.user_id,
                    auto_execute=False,
                    authenticated_binding=principal.mod_authorization,
                )
                if run is not None and run.status == "queued":
                    if isinstance(get_agent_run_repository(), SQLAlchemyAgentRunRepository):
                        notify_agent_task_dispatcher()
                    else:
                        _enqueue_run(run, requested_by=principal.user_id)
            if run is None:
                return JSONResponse(
                    {"success": False, "message": "原任务已不存在"}, status_code=404
                )
            response = _run_response(run, principal=principal)
            response["verification"] = report
            return response
        except (ApprovalGrantError, ValueError):
            logger.warning("agent verification recovery rejected", exc_info=True)
            return JSONResponse(
                {
                    "success": False,
                    "message": "任务或授权状态已变化，核验未触发业务重做；请刷新后核对原任务",
                },
                status_code=409,
            )
        except RECOVERABLE_ERRORS:
            return _internal_error_response("recheck agent verification")


@router.post("/api/agent/runs/{run_id}/clarification", response_model=None)
def answer_agent_clarification(
    run_id: str,
    body: dict[str, Any] = Body(default_factory=dict),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    step_id, parameters = body.get("step_id"), body.get("parameters")
    if not isinstance(step_id, str) or not step_id.strip() or not isinstance(parameters, dict):
        return JSONResponse(
            {"success": False, "message": "请提供 step_id 和参数对象"}, status_code=400
        )
    try:
        with run_operation_lock(run_id):
            orchestrator = AgentOrchestrator()
            _, error = _owned_run(orchestrator, run_id, principal)
            if error is not None:
                return error
            run = orchestrator.stage_clarification_answer(
                run_id, step_id=step_id, parameters=parameters, requested_by=principal.user_id
            )
        if run is None:
            return JSONResponse({"success": False, "message": "agent run 不存在"}, status_code=404)
        _enqueue_run(run, requested_by=principal.user_id)
        return JSONResponse(_run_response(run, principal=principal), status_code=202)
    except ClarificationAnswerError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    except RECOVERABLE_ERRORS:
        return _internal_error_response("answer agent clarification")


@router.post("/api/agent/runs/{run_id}/continue", response_model=None)
def continue_agent_run(
    run_id: str,
    body: dict[str, Any] = Body(default_factory=dict),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    data = body or {}
    runtime_context = data.get("runtime_context") or {}
    if not isinstance(runtime_context, dict):
        return JSONResponse(
            {"success": False, "message": "runtime_context 必须是对象"},
            status_code=400,
        )
    try:
        with run_operation_lock(run_id):
            orchestrator = AgentOrchestrator()
            current, error = _owned_run(orchestrator, run_id, principal)
            if error is not None:
                return error
            if current is None:
                return _internal_error_response("approve agent run")
            original_context = current.metadata.get("runtime_context") or {}
            if "tenant_id" in runtime_context and str(runtime_context["tenant_id"] or "") != str(
                original_context.get("tenant_id") or ""
            ):
                return JSONResponse(
                    {"success": False, "message": "不能更改任务的租户范围"}, status_code=400
                )
            runs = get_agent_run_repository()
            queue = get_task_execution_repository()
            execution = queue.get(run_id)
            if execution is not None and execution.state in {
                "rejected",
                "completed",
                "succeeded",
                "cancelled",
                "failed",
                "timed_out",
            }:
                return JSONResponse(
                    {"success": False, "message": "任务已结束，不能审批通过后执行"},
                    status_code=409,
                )
            if isinstance(runs, SQLAlchemyAgentRunRepository):
                durable = True
                if not isinstance(queue, SQLAlchemyTaskExecutionRepository):
                    raise ApprovalGrantStorageError("持久化审批需要持久化队列")
                run: AgentRun | None = approve_and_enqueue(
                    runs,
                    queue,
                    run_id=run_id,
                    token=str(data.get("approval_grant") or ""),
                    principal_id=principal.user_id,
                    runtime_context=runtime_context,
                    authenticated_binding=principal.mod_authorization,
                    authenticated_actor_binding=principal.actor_authorization,
                )
            else:
                durable = False
                from app.application.agent_orchestrator.session_renewal import (
                    renew_approval_session,
                )

                renew_approval_session(
                    current,
                    principal_id=principal.user_id,
                    authenticated_binding=principal.mod_authorization,
                    authenticated_actor_binding=principal.actor_authorization,
                )
                claims = consume_approval_grant(
                    str(data.get("approval_grant") or ""),
                    run=current,
                    principal_id=principal.user_id,
                )
                run = orchestrator.stage_approved_run(
                    run_id,
                    approved_by=principal.user_id,
                    approved_step_id=str(claims["step_id"]),
                    runtime_context=runtime_context,
                    authenticated_binding=principal.mod_authorization,
                    authenticated_actor_binding=principal.actor_authorization,
                    approval_claims=claims,
                )
        if run is None:
            return JSONResponse(
                {"success": False, "message": "agent run 不存在"},
                status_code=404,
            )
        if durable:
            notify_agent_task_dispatcher()
        elif run.status == "queued":
            _enqueue_run(run, requested_by=principal.user_id)
        return JSONResponse(_run_response(run, principal=principal), status_code=202)
    except ApprovalGrantStorageError:
        return JSONResponse(
            {"success": False, "message": "审批存储暂时不可用，请稍后重试"}, status_code=503
        )
    except ApprovalGrantError as exc:
        # 对外仍是统一的 403 文案；内部原因写日志，便于排查“点了没反应”（#2289）。
        logger.warning("agent run %s approval refused: %s", run_id, exc)
        return JSONResponse(
            {"success": False, "message": _PUBLIC_APPROVAL_ERROR},
            status_code=403,
        )
    except RECOVERABLE_ERRORS:
        return _internal_error_response("continue agent run")


def _control_agent_run(
    run_id: str,
    *,
    action: str,
    principal: AgentPrincipal,
    runtime_context: dict[str, Any] | None = None,
    control_input: dict[str, Any] | None = None,
    parent_control: tuple[str, int] | None = None,
) -> dict[str, Any] | JSONResponse:
    def apply_control() -> dict[str, Any] | JSONResponse:
        orchestrator = AgentOrchestrator()
        durable_resume = False
        current, error = _owned_run(orchestrator, run_id, principal)
        if error is not None:
            return error
        assert current is not None
        if current.metadata.get("runtime_type") == "xiaox":
            from app.fastapi_routes.domains.agent.route_support import control_xiaox_run

            return control_xiaox_run(
                current,
                action=action,
                principal=principal,
                orchestrator=orchestrator,
                body=control_input or {"runtime_context": runtime_context or {}},
            )
        if action == "resume":
            from app.fastapi_routes.domains.agent.route_support import guard_xiaox_child_control

            denied = guard_xiaox_child_control(
                current,
                action=action,
                principal=principal,
                orchestrator=orchestrator,
                parent_control=parent_control,
            )
            if denied is not None:
                return denied
        if action == "resume" and requires_retry_reconciliation(current):
            return JSONResponse(
                {"success": False, "message": "任务执行结果需要人工核对，暂不能恢复"},
                status_code=409,
            )
        if action == "pause":
            run = orchestrator.pause_run(run_id, requested_by=principal.user_id)
        elif action == "cancel":
            run = orchestrator.cancel_run(run_id, requested_by=principal.user_id)
        else:
            runs = get_agent_run_repository()
            queue = get_task_execution_repository()
            if isinstance(runs, SQLAlchemyAgentRunRepository):
                from app.application.agent_orchestrator.resume_transaction import resume_and_enqueue

                if not isinstance(queue, SQLAlchemyTaskExecutionRepository):
                    raise ApprovalGrantStorageError("持久化恢复需要持久化队列")
                run = resume_and_enqueue(
                    runs,
                    queue,
                    run_id=run_id,
                    principal_id=principal.user_id,
                    runtime_context=runtime_context or {},
                    authenticated_binding=principal.mod_authorization,
                    authenticated_actor_binding=principal.actor_authorization,
                )
                durable_resume = True
            else:
                run = orchestrator.stage_resume_run(
                    run_id,
                    requested_by=principal.user_id,
                    runtime_context=runtime_context,
                    authenticated_binding=principal.mod_authorization,
                    authenticated_actor_binding=principal.actor_authorization,
                )
        if run is None:
            return JSONResponse(
                {"success": False, "message": "agent run 不存在"},
                status_code=404,
            )
        if run.status == "queued":
            if durable_resume:
                notify_agent_task_dispatcher()
            else:
                _enqueue_run(run, requested_by=principal.user_id)
        else:
            _sync_execution_terminal_state(run)
        response = _run_response(run, principal=principal)
        return JSONResponse(response, status_code=202 if run.status == "queued" else 200)

    # Pause/cancel must be able to persist their command while another worker is
    # executing the run. Resume remains serialized with approval/retry mutations.
    if action in {"pause", "cancel"}:
        return apply_control()
    with run_operation_lock(run_id):
        return apply_control()


@router.post("/api/agent/runs/{run_id}/pause", response_model=None)
def pause_agent_run(
    run_id: str,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    return _control_agent_run(run_id, action="pause", principal=principal)


@router.post("/api/agent/runs/{run_id}/cancel", response_model=None)
def cancel_agent_run(
    run_id: str,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    return _control_agent_run(run_id, action="cancel", principal=principal)


@router.post("/api/agent/runs/{run_id}/resume", response_model=None)
def resume_agent_run(
    run_id: str,
    body: dict[str, Any] = Body(default_factory=dict),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    runtime_context = (body or {}).get("runtime_context") or {}
    if not isinstance(runtime_context, dict):
        return JSONResponse(
            {"success": False, "message": "runtime_context 必须是对象"}, status_code=400
        )
    try:
        return _control_agent_run(
            run_id,
            action="resume",
            principal=principal,
            runtime_context=runtime_context,
            control_input=body,
        )
    except RuntimeContextOwnershipError:
        return JSONResponse(
            {"success": False, "message": "不能更改任务的租户范围"}, status_code=400
        )
    except ApprovalGrantError:
        return JSONResponse(
            {"success": False, "message": "任务授权或状态已变化，请先核对"}, status_code=403
        )
    except RECOVERABLE_ERRORS:
        return _internal_error_response("resume agent run")


@router.post("/api/agent/runs/{run_id}/retry", response_model=None)
def retry_agent_run(
    run_id: str,
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    with run_operation_lock(run_id):
        orchestrator = AgentOrchestrator()
        run, error = _owned_run(orchestrator, run_id, principal)
        if error is not None:
            return error
        assert run is not None
        if run.metadata.get("runtime_type") == "xiaox":
            from app.fastapi_routes.domains.agent.route_support import control_xiaox_run

            return control_xiaox_run(
                run, action="retry", principal=principal, orchestrator=orchestrator
            )
        from app.fastapi_routes.domains.agent.route_support import guard_xiaox_child_control

        denied = guard_xiaox_child_control(
            run, action="retry", principal=principal, orchestrator=orchestrator
        )
        if denied is not None:
            return denied
        if (
            run.status in {"queued", "running", "retrying"}
            and (run.metadata.get("recovery") or {}).get("state") == "safe_checkpoint_resume"
        ):
            return _run_reference_response(run)
        if run.status not in {"failed", "blocked"}:
            return JSONResponse(
                {"success": False, "message": "只有失败或阻塞任务可续跑；重新执行业务请提交新任务"},
                status_code=409,
            )
        if requires_retry_reconciliation(run):
            message = "任务执行结果需要人工核对，暂不能重试"
            if run.metadata.get("trace_mode") == "desktop_observed_tool":
                message = "该观察记录不能作为执行任务重试"
            return JSONResponse(
                {"success": False, "message": message},
                status_code=409,
            )
        try:
            retried = orchestrator.retry_run(
                run_id,
                requested_by=principal.user_id,
                auto_execute=False,
                authenticated_binding=principal.mod_authorization,
                authenticated_actor_binding=principal.actor_authorization,
            )
            if retried is not None and retried.status == "queued":
                if isinstance(get_agent_run_repository(), SQLAlchemyAgentRunRepository):
                    notify_agent_task_dispatcher()
                else:
                    _enqueue_run(retried, requested_by=principal.user_id)
            return _run_reference_response(retried)
        except (ApprovalGrantError, ValueError):
            logger.warning("agent retry rejected", exc_info=True)
            return JSONResponse(
                {
                    "success": False,
                    "message": "任务当前状态不允许续跑，请刷新后核对原任务及审批状态",
                },
                status_code=409,
            )
        except RECOVERABLE_ERRORS:
            return _internal_error_response("retry agent run")
