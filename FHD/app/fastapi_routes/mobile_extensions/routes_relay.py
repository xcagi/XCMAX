"""RelayRoutes: explicit collaborators for one mobile capability."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.application.mobile_extensions.protocols import (
    MobilePrincipal,
    MobileRelayServiceFactory,
    MobileUserIdentityCall,
    MobileUserPublicDictCall,
    PairingRateAllowedCall,
    RelayMobileAuthPayloadCall,
    UserDependency,
)
from app.application.mobile_relay_ports import RelayDesktopOffline, RelayTaskConflict
from app.application.super_employee.relay import EXTERNAL_KINDS, CanonicalRelayRequired
from app.fastapi_routes.mobile_extensions.models import (
    RelayDesktopCompleteBody,
    RelayDesktopPollBody,
    RelayDesktopRegisterBody,
    RelayDesktopRenewBody,
    RelayMobileBindAccountBody,
    RelayTaskCreateBody,
)
from app.utils.device_system.mobile_api import format_mobile_response
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RelayRoutesPorts:
    pairing_rate_allowed: PairingRateAllowedCall
    mobile_relay_service: MobileRelayServiceFactory
    mobile_user_identity: MobileUserIdentityCall
    mobile_user_public_dict: MobileUserPublicDictCall
    relay_mobile_auth_payload: RelayMobileAuthPayloadCall


class RelayRoutes:
    def __init__(self, ports: RelayRoutesPorts, get_user: UserDependency) -> None:
        self.ports = ports
        self.router = router = APIRouter()

        @router.post("/relay/desktop/register", response_model=None)
        async def mobile_relay_desktop_register(
            body: RelayDesktopRegisterBody, request: Request
        ) -> object:
            """Desktop runtime registers a long-lived cloud relay binding session."""
            if not body.device_id.strip():
                return JSONResponse(
                    format_mobile_response(None, "设备身份无效", success=False, code=400),
                    status_code=400,
                )
            from app.security.lan_ip import get_client_ip

            trusted = os.environ.get("LAN_TRUSTED_PROXIES", "").split(",")
            ip = get_client_ip(request.scope, trusted)
            if not ip or not ports.pairing_rate_allowed(
                ip, "mobile-relay-desktop-register", 100, 86400
            ):
                return JSONResponse(
                    format_mobile_response(None, "注册过于频繁", success=False, code=429),
                    status_code=429,
                )
            try:
                data = ports.mobile_relay_service().register_desktop(
                    label=body.label,
                    device_id=body.device_id,
                    capabilities=body.capabilities,
                    relay_base_url=body.relay_base_url,
                    public_key=getattr(body, "public_key", ""),
                )
                return format_mobile_response(data=data)
            except RECOVERABLE_ERRORS:
                logger.exception("mobile_relay_desktop_register")
                return JSONResponse(
                    format_mobile_response(None, "桌面端注册失败", success=False, code=500),
                    status_code=500,
                )

        self.mobile_relay_desktop_register = mobile_relay_desktop_register

        @router.post("/relay/desktop/renew", response_model=None)
        async def mobile_relay_desktop_renew(
            body: RelayDesktopRenewBody, request: Request
        ) -> object:
            from app.security.lan_ip import get_client_ip

            trusted = os.environ.get("LAN_TRUSTED_PROXIES", "").split(",")
            ip = get_client_ip(request.scope, trusted)
            if not ip or not ports.pairing_rate_allowed(
                ip, "mobile-relay-desktop-renew", 1000, 86400
            ):
                return JSONResponse(
                    format_mobile_response(None, "刷新过于频繁", success=False, code=429),
                    status_code=429,
                )
            try:
                data = ports.mobile_relay_service().renew_desktop_pairing(
                    relay_id=body.relay_id,
                    desktop_token=body.desktop_token,
                    public_key=getattr(body, "public_key", ""),
                )
                if data:
                    return format_mobile_response(data=data)
                return JSONResponse(
                    format_mobile_response(None, "设备不存在或已撤销", success=False, code=404),
                    status_code=404,
                )
            except RECOVERABLE_ERRORS:
                logger.exception("mobile_relay_desktop_renew")
                return JSONResponse(
                    format_mobile_response(None, "设备码刷新失败", success=False, code=500),
                    status_code=500,
                )

        self.mobile_relay_desktop_renew = mobile_relay_desktop_renew

        @router.post("/relay/mobile/bind-account", response_model=None)
        async def mobile_relay_bind_account(
            body: RelayMobileBindAccountBody, user: MobilePrincipal | None = Depends(get_user)
        ) -> object:
            uid, username = ports.mobile_user_identity(user)
            if uid <= 0 or not getattr(user, "is_active", False):
                return JSONResponse(
                    format_mobile_response(None, "未授权", success=False, code=401),
                    status_code=401,
                )
            code = body.pairing_code.strip()
            if len(code) != 6 or not code.isdigit():
                return JSONResponse(
                    format_mobile_response(None, "设备码无效", success=False, code=400),
                    status_code=400,
                )
            if not ports.pairing_rate_allowed(str(uid), "mobile-relay-pairing-code", 5, 3600):
                return JSONResponse(
                    format_mobile_response(None, "尝试过多，请稍后重试", success=False, code=429),
                    status_code=429,
                )
            try:
                desktop = ports.mobile_relay_service().bind_mobile_by_account(
                    user_id=uid,
                    username=username,
                    relay_id=body.relay_id,
                    pairing_code=body.pairing_code,
                )
                if not desktop:
                    return JSONResponse(
                        format_mobile_response(
                            None, "未找到可绑定的电脑执行端", success=False, code=404
                        ),
                        status_code=404,
                    )
                user_public = ports.mobile_user_public_dict(user)
                return format_mobile_response(
                    data={
                        "desktop": desktop,
                        "relay_id": desktop.get("relay_id"),
                        **ports.relay_mobile_auth_payload(user_public, desktop),
                    }
                )
            except RECOVERABLE_ERRORS:
                logger.exception("mobile_relay_bind_account")
                return JSONResponse(
                    format_mobile_response(None, "账号绑定失败", success=False, code=500),
                    status_code=500,
                )

        self.mobile_relay_bind_account = mobile_relay_bind_account

        @router.get("/relay/mobile/desktops", response_model=None)
        async def mobile_relay_desktops(user: MobilePrincipal | None = Depends(get_user)) -> object:
            uid, _ = ports.mobile_user_identity(user)
            if uid <= 0:
                return JSONResponse(
                    format_mobile_response(None, "未授权", success=False, code=401),
                    status_code=401,
                )
            try:
                items = ports.mobile_relay_service().list_desktops(user_id=uid)
                return format_mobile_response(data={"items": items, "count": len(items)})
            except RECOVERABLE_ERRORS:
                logger.exception("mobile_relay_desktops")
                return JSONResponse(
                    format_mobile_response(None, "暂时无法获取桌面端", success=False, code=500),
                    status_code=500,
                )

        self.mobile_relay_desktops = mobile_relay_desktops

        @router.post("/relay/tasks", response_model=None)
        async def mobile_relay_create_task(
            body: RelayTaskCreateBody,
            request: Request,
            user: MobilePrincipal | None = Depends(get_user),
        ) -> object:
            uid, _ = ports.mobile_user_identity(user)
            if uid <= 0:
                return JSONResponse(
                    format_mobile_response(None, "未授权", success=False, code=401),
                    status_code=401,
                )
            try:
                payload = dict(body.payload or {})
                kind = str(body.kind or "").strip() or "codex.invoke"
                if kind in EXTERNAL_KINDS:
                    from app.application.super_employee.relay import submit
                    from app.fastapi_routes.domains.agent.route_support import (
                        request_runtime_context,
                    )

                    task = submit(
                        user_id=uid,
                        relay_id=body.relay_id,
                        kind=kind,
                        payload=payload,
                        client_request_id=body.client_request_id,
                        context=request_runtime_context(request),
                        relay_service=ports.mobile_relay_service(),
                    )
                else:
                    payload["user_id"] = uid
                    task = ports.mobile_relay_service().create_task(
                        user_id=uid,
                        relay_id=body.relay_id,
                        kind=kind,
                        payload=payload,
                        client_request_id=getattr(body, "client_request_id", None),
                    )
                if not task:
                    return JSONResponse(
                        format_mobile_response(
                            None, "未找到已绑定的电脑执行端", success=False, code=404
                        ),
                        status_code=404,
                    )
                return format_mobile_response(data={"task": task})
            except (CanonicalRelayRequired, HTTPException):
                return JSONResponse(
                    format_mobile_response(
                        {"error_code": "canonical_runtime_required"},
                        "外部工具须使用当前管理端登录授权并完成原任务审批",
                        success=False,
                        code=403,
                    ),
                    status_code=403,
                )
            except RelayDesktopOffline:
                return JSONResponse(
                    format_mobile_response(
                        None,
                        "电脑离线，仅可查看已有任务回执；请连接电脑后重新发起。",
                        success=False,
                        code=409,
                    ),
                    status_code=409,
                )
            except RelayTaskConflict:
                return JSONResponse(
                    format_mobile_response(
                        None, "该请求标识已绑定其他任务内容，请查询原任务", success=False, code=409
                    ),
                    status_code=409,
                )
            except ValueError:
                return JSONResponse(
                    format_mobile_response(
                        None, "任务请求标识无效或内容未端到端加密", success=False, code=400
                    ),
                    status_code=400,
                )
            except RECOVERABLE_ERRORS:
                logger.exception("mobile_relay_create_task")
                return JSONResponse(
                    format_mobile_response(None, "任务创建失败", success=False, code=500),
                    status_code=500,
                )

        self.mobile_relay_create_task = mobile_relay_create_task

        @router.get("/relay/tasks", response_model=None)
        async def mobile_relay_task_by_request(
            request: Request,
            relay_id: str = Query(..., min_length=8, max_length=80),
            client_request_id: str = Query(..., min_length=1, max_length=160),
            user: MobilePrincipal | None = Depends(get_user),
        ) -> object:
            uid, _ = ports.mobile_user_identity(user)
            if uid <= 0:
                return JSONResponse(
                    format_mobile_response(None, "未授权", success=False, code=401),
                    status_code=401,
                )
            try:
                task = ports.mobile_relay_service().get_task_by_request(
                    user_id=uid, relay_id=relay_id, client_request_id=client_request_id
                )
                if not task:
                    from app.application.super_employee.relay import lookup
                    from app.fastapi_routes.domains.agent.route_support import (
                        request_runtime_context,
                    )

                    try:
                        task = lookup(
                            user_id=uid,
                            relay_id=relay_id,
                            client_request_id=client_request_id,
                            context=request_runtime_context(request),
                            relay_service=ports.mobile_relay_service(),
                        )
                    except (CanonicalRelayRequired, HTTPException):
                        task = None
            except ValueError:
                return JSONResponse(
                    format_mobile_response(None, "任务请求标识无效", success=False, code=400),
                    status_code=400,
                )
            if not task:
                return JSONResponse(
                    format_mobile_response(None, "任务不存在", success=False, code=404),
                    status_code=404,
                )
            from app.application.super_employee.relay import project_existing

            return format_mobile_response(data={"task": project_existing(task)})

        self.mobile_relay_task_by_request = mobile_relay_task_by_request

        @router.get("/relay/tasks/{task_id}", response_model=None)
        async def mobile_relay_task_status(
            task_id: str, request: Request, user: MobilePrincipal | None = Depends(get_user)
        ) -> object:
            uid, _ = ports.mobile_user_identity(user)
            if uid <= 0:
                return JSONResponse(
                    format_mobile_response(None, "未授权", success=False, code=401),
                    status_code=401,
                )
            task = ports.mobile_relay_service().get_task(user_id=uid, task_id=task_id)
            if not task and task_id.startswith("run_"):
                from app.application.super_employee.relay import lookup
                from app.fastapi_routes.domains.agent.route_support import request_runtime_context

                try:
                    task = lookup(
                        user_id=uid,
                        run_id=task_id,
                        context=request_runtime_context(request),
                        relay_service=ports.mobile_relay_service(),
                    )
                except (CanonicalRelayRequired, HTTPException):
                    task = None
            if not task:
                return JSONResponse(
                    format_mobile_response(None, "任务不存在", success=False, code=404),
                    status_code=404,
                )
            from app.application.super_employee.relay import project_existing

            return format_mobile_response(data={"task": project_existing(task)})

        self.mobile_relay_task_status = mobile_relay_task_status

        @router.post("/relay/tasks/{task_id}/cancel", response_model=None)
        async def mobile_relay_task_cancel(
            task_id: str, request: Request, user: MobilePrincipal | None = Depends(get_user)
        ) -> object:
            uid, _ = ports.mobile_user_identity(user)
            if uid <= 0:
                return JSONResponse(
                    format_mobile_response(None, "未授权", success=False, code=401),
                    status_code=401,
                )
            from app.application.super_employee.relay import cancel, project_existing

            service = ports.mobile_relay_service()
            original = project_existing(service.get_task(user_id=uid, task_id=task_id))
            if task_id.startswith("run_") or (original or {}).get("canonical") is True:
                from app.fastapi_routes.domains.agent.route_support import request_runtime_context

                try:
                    task = cancel(
                        user_id=uid,
                        task_id=task_id,
                        context=request_runtime_context(request),
                        relay_service=service,
                    )
                except (CanonicalRelayRequired, HTTPException):
                    return JSONResponse(
                        format_mobile_response(
                            None, "取消原任务需要当前可信登录会话", success=False, code=403
                        ),
                        status_code=403,
                    )
            else:
                task = service.cancel_task(user_id=uid, task_id=task_id)
            if not task:
                return JSONResponse(
                    format_mobile_response(None, "任务不存在", success=False, code=404),
                    status_code=404,
                )
            return format_mobile_response(data={"task": task})

        self.mobile_relay_task_cancel = mobile_relay_task_cancel

        @router.post("/relay/desktop/poll", response_model=None)
        async def mobile_relay_desktop_poll(body: RelayDesktopPollBody) -> object:
            try:
                data = ports.mobile_relay_service().poll_desktop(
                    relay_id=body.relay_id,
                    desktop_token=body.desktop_token,
                    max_tasks=body.max_tasks,
                )
                if not data:
                    return JSONResponse(
                        format_mobile_response(None, "中继桌面凭证无效", success=False, code=404),
                        status_code=404,
                    )
                return format_mobile_response(data=data)
            except RECOVERABLE_ERRORS:
                logger.exception("mobile_relay_desktop_poll")
                return JSONResponse(
                    format_mobile_response(None, "轮询桌面任务失败", success=False, code=500),
                    status_code=500,
                )

        self.mobile_relay_desktop_poll = mobile_relay_desktop_poll

        @router.post("/relay/desktop/tasks/{task_id}/complete", response_model=None)
        async def mobile_relay_desktop_complete(
            task_id: str, body: RelayDesktopCompleteBody
        ) -> object:
            try:
                task = ports.mobile_relay_service().complete_desktop_task(
                    relay_id=body.relay_id,
                    desktop_token=body.desktop_token,
                    task_id=task_id,
                    status=body.status,
                    result=body.result,
                )
                if not task:
                    return JSONResponse(
                        format_mobile_response(None, "任务或桌面凭证无效", success=False, code=404),
                        status_code=404,
                    )
                return format_mobile_response(data={"task": task})
            except ValueError:
                return JSONResponse(
                    format_mobile_response(
                        None, "任务结果必须端到端加密后回传", success=False, code=400
                    ),
                    status_code=400,
                )
            except RECOVERABLE_ERRORS:
                logger.exception("mobile_relay_desktop_complete")
                return JSONResponse(
                    format_mobile_response(None, "任务完成回传失败", success=False, code=500),
                    status_code=500,
                )

        self.mobile_relay_desktop_complete = mobile_relay_desktop_complete
