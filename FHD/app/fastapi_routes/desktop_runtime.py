from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

from app.desktop_runtime import (
    build_sqlite_to_postgres_sync_plan,
    ensure_desktop_dirs,
    is_desktop_mode,
    is_valid_remote_database_url,
    load_database_storage_catalog,
    load_deployment_catalog,
    load_or_create_deployment_profile,
    load_or_create_profile,
    mode_by_id,
    redact_database_url,
    resolve_effective_mode_id,
    resolve_storage_mode,
    save_deployment_profile,
    save_profile,
)
from app.desktop_runtime.model_downloader import ModelAsset, download_model, load_manifest
from app.desktop_runtime.support_bundle import build_support_bundle_zip
from app.infrastructure.auth.dependencies import get_logged_in_user
from app.runtime_integrity import merge_public_degradation, runtime_integrity_snapshot
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.security.safe_download_path import (
    UnsafeDownloadPathError,
    resolve_under_allowed_dirs,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/desktop", tags=["desktop-runtime"])

_MAX_CRASH_DUMP_BYTES = 20 * 1024 * 1024
_MAX_CRASH_JSON_BYTES = 1024 * 1024
_ALLOWED_CRASH_SUFFIXES = {".dmp", ".zip", ".json", ".txt", ".log"}


class DownloadModelRequest(BaseModel):
    name: str
    version: str
    url: str
    sha256: str
    size: int | None = None


class DeploymentSettingsUpdate(BaseModel):
    mode: str | None = None
    networkScope: Literal["lan", "public"] | None = None
    aiMode: Literal["online", "offline"] | None = None
    performanceProfile: Literal["conservative", "balanced", "performance"] | None = None
    databaseMode: Literal["local_sqlite", "remote_postgresql"] | None = None
    postgresUrl: str | None = None
    postgres_url: str | None = None


class RuntimeQualificationRequest(BaseModel):
    retry: bool = False


@router.get("/agent-runtime/qualification")
async def account_runtime_qualification_status(request: Request, user=Depends(get_logged_in_user)):
    """Read the current account/route receipt without starting a model attempt."""
    from app.application.agent_runtime.configuration import (
        get_account_runtime_status,
        public_runtime_failure,
        runtime_qualification_status,
    )
    from app.application.modstore_conversation_app import request_model_scope
    from app.infrastructure.xiaox.policy import RuntimePolicyError, runtime_settings

    managed_by = (
        "deployment" if os.environ.get("XCAGI_AGENT_RUNTIME_CONFIG", "").strip() else "account"
    )
    try:
        if managed_by == "deployment":
            status = await asyncio.to_thread(runtime_qualification_status, runtime_settings())
        else:
            with request_model_scope(request):
                status = await asyncio.to_thread(get_account_runtime_status, str(user.id))
        return JSONResponse(
            {**status, "managed_by": managed_by}, headers={"Cache-Control": "no-store"}
        )
    except RuntimePolicyError as exc:
        return JSONResponse(
            {
                "success": False,
                "qualification": "blocked",
                "managed_by": managed_by,
                **public_runtime_failure(exc),
            },
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )


@router.post("/agent-runtime/qualification")
async def qualify_account_runtime(
    body: RuntimeQualificationRequest, request: Request, user=Depends(get_logged_in_user)
):
    """Run or explicitly retry only this authenticated account's exact model route."""
    from app.application.agent_runtime.configuration import (
        get_account_runtime_settings,
        public_runtime_failure,
    )
    from app.application.modstore_conversation_app import request_model_scope
    from app.infrastructure.xiaox.policy import CODEX_VERSION, RuntimePolicyError, runtime_settings

    try:
        if os.environ.get("XCAGI_AGENT_RUNTIME_CONFIG", "").strip():
            # Report the same explicit deployment used by actual tasks. An
            # account button cannot write a shared operator qualification path.
            settings = runtime_settings()
            settings.require_qualified().token()
            if settings.runtime_root is None:
                raise RuntimePolicyError("Xiaox private runtime_root is required")
        else:
            with request_model_scope(request):
                settings = await asyncio.to_thread(
                    get_account_runtime_settings, str(user.id), retry=body.retry
                )
        return {
            "success": True,
            "runtime": "xiaox",
            "codex_version": CODEX_VERSION,
            "qualification": "passed",
            "route": settings.require_qualified().runtime_identity(),
        }
    except RuntimePolicyError as exc:
        return JSONResponse(
            {
                "success": False,
                **public_runtime_failure(exc),
            },
            status_code=409,
        )


class UpdateInstallationReceiptReport(BaseModel):
    installation_id: str
    idempotency_key: str
    channel: str = "stable"
    platform: str = ""
    target_version: str = ""
    target_build_sha: str = ""
    installed_version: str = ""
    installed_build_sha: str = ""
    status: str
    error: str = ""
    source: str = "desktop_ota"
    reported_at: datetime | None = None


@router.post("/update-install-receipts/report")
async def report_update_install_receipt(body: UpdateInstallationReceiptReport, request: Request):
    """由 Electron 主进程在更新后稳定启动或回滚后调用。"""
    if not is_desktop_mode():
        raise HTTPException(403, "仅桌面运行时可上报安装回执")
    client_host = str(getattr(getattr(request, "client", None), "host", "") or "")
    if client_host not in {"127.0.0.1", "::1", "testclient"}:
        raise HTTPException(403, "安装回执只接受本机调用")
    if body.status not in {"installed", "failed", "rolled_back"}:
        raise HTTPException(422, "无效的安装回执状态")
    from app.fastapi_routes.market_account import (
        _proxy_json,
        latest_session_market_token,
    )

    token = latest_session_market_token()
    if not token:
        raise HTTPException(409, "当前桌面会话未绑定市场账号，回执已留在本机等待重试")
    return await _proxy_json(
        "POST",
        "/api/update-installations/receipts",
        json_body=body.model_dump(mode="json"),
        authorization=token,
        timeout=10.0,
        retries=2,
    )


@router.get("/status")
def desktop_status(request: Request):
    dirs = ensure_desktop_dirs(os.environ.get("XCAGI_DATA_DIR"))
    db_url = os.environ.get("DATABASE_URL", "")
    prof_path, profile = load_or_create_profile(dirs["root"])
    storage_mode = resolve_storage_mode(db_url, profile)
    app = request.app
    mods_full = bool(getattr(app.state, "mods_full_load_done", False))
    mods_bg = bool(getattr(app.state, "mods_background_load_scheduled", False))
    routes_ready = not bool(getattr(app.state, "deferred_routes_pending", False))
    timing: dict = {}
    try:
        from app.fastapi_app.startup_timing import startup_timing_snapshot

        timing = startup_timing_snapshot()
    except RECOVERABLE_ERRORS:
        timing = {}
    db_recovery = _resolve_db_recovery_status()
    last_backup = _resolve_last_backup(dirs)
    runtime = runtime_integrity_snapshot(app)
    public = {
        "status": runtime["status"],
        "degradedReasons": list(runtime["degraded_reasons"]),
        "runtime": runtime,
    }
    try:
        from app.neuro_bus.integrations.fastapi_integration import get_neurobus_health
        from app.neuro_bus.integrations.intent_integration import is_neuro_stack_enabled

        neuro = get_neurobus_health() if is_neuro_stack_enabled() else {"enabled": False}
    except RECOVERABLE_ERRORS:
        neuro = {"enabled": True, "error": "unavailable"}
    merge_public_degradation(public, neuro)
    return {
        "desktopMode": is_desktop_mode(),
        "dataDir": str(dirs["root"]),
        "database": str(dirs["data"] / "xcagi.db"),
        "modsDir": str(dirs["mods"]),
        "modelsDir": str(dirs["models"]),
        "webModeCompatible": True,
        "storageMode": storage_mode,
        "databaseUrlRedacted": redact_database_url(db_url),
        "profilePath": str(prof_path),
        "modsRoutesLoaded": bool(getattr(app.state, "mods_routes_loaded", False)),
        "modsFullLoadDone": mods_full,
        "modsBackgroundLoadScheduled": mods_bg,
        "appRoutesReady": routes_ready,
        "readyForUi": routes_ready,
        "runtimeStatus": public["status"],
        "degraded": public["status"] != "healthy",
        "degradedReasons": public["degradedReasons"],
        "capabilities": public.get("capabilities") or {},
        "runtimeIntegrity": runtime,
        "modsReady": mods_full or not mods_bg,
        "startupTiming": timing,
        "dbRecovery": db_recovery,
        "lastBackup": last_backup,
    }


def _require_desktop_deployment_actor(user=Depends(get_logged_in_user)):
    """Only the active desktop user's session may access local deployment secrets."""
    if not is_desktop_mode():
        raise HTTPException(status_code=403, detail="部署配置仅在桌面运行时可用")
    return user


@router.get("/deployment", response_model=dict[str, object])
def desktop_deployment_status(_user=Depends(_require_desktop_deployment_actor)):
    """Return the active desktop deployment, database, and migration plan."""
    dirs = ensure_desktop_dirs(os.environ.get("XCAGI_DATA_DIR"))
    catalog = load_deployment_catalog()
    database_storage_catalog = load_database_storage_catalog()
    deployment_path, deployment_profile = load_or_create_deployment_profile(dirs["root"], catalog)
    db_profile_path, db_profile = load_or_create_profile(dirs["root"])
    db_url = os.environ.get("DATABASE_URL", "")
    storage_mode = resolve_storage_mode("", db_profile)
    current_mode_id = resolve_effective_mode_id(
        catalog, deployment_profile, storage_mode=storage_mode
    )
    current_mode = mode_by_id(catalog, current_mode_id) or {}
    remote = db_profile.get("remote") if isinstance(db_profile.get("remote"), dict) else {}
    postgres_url = str(remote.get("database_url") or "").strip()
    sqlite_path = str(dirs["data"] / "xcagi.db")
    sync_plan = build_sqlite_to_postgres_sync_plan(
        database_storage_catalog,
        sqlite_path=sqlite_path,
        postgres_url="<postgres-url>",
        data_root=str(dirs["root"]),
    )
    return {
        "success": True,
        "desktopMode": is_desktop_mode(),
        "catalog": catalog,
        "databaseStorageCatalog": database_storage_catalog,
        "modes": catalog.get("modes") or [],
        "currentMode": current_mode_id,
        "currentModeDetail": current_mode,
        "deploymentProfilePath": str(deployment_path),
        "databaseProfilePath": str(db_profile_path),
        "database": {
            "storageMode": storage_mode,
            "sqlitePath": sqlite_path,
            "databaseUrlRedacted": redact_database_url(db_url),
            "postgresUrlRedacted": redact_database_url(postgres_url),
        },
        "effective": {
            "mode": current_mode_id,
            "networkScope": deployment_profile["networkScope"],
            "aiMode": deployment_profile["aiMode"],
            "databaseMode": storage_mode,
            "mobileConnection": "lan_direct"
            if deployment_profile["networkScope"] == "lan"
            else "public_relay_with_lan_fallback",
            "performanceProfile": deployment_profile["performanceProfile"],
            "allowsOutbound": deployment_profile["networkScope"] == "public",
            "requiresPostgresql": False,
        },
        "syncPlan": sync_plan,
        "restartRequired": False,
    }


@router.put("/deployment", response_model=dict[str, object])
def update_desktop_deployment_settings(
    request: DeploymentSettingsUpdate,
    _user=Depends(_require_desktop_deployment_actor),
):
    """Persist independent deployment axes; database changes require explicit intent."""
    from sqlalchemy.engine import make_url

    from app.desktop_runtime.deployment_modes import DEPLOYMENT_AXES
    from app.infrastructure.db.mod_database_url import (
        UnreconciledModDatabase,
        require_reconciled_mod_databases,
    )

    dirs = ensure_desktop_dirs(os.environ.get("XCAGI_DATA_DIR"))
    catalog = load_deployment_catalog()
    _, previous = load_or_create_deployment_profile(dirs["root"], catalog)
    mode_id = str(request.mode or previous["mode"]).strip()
    mode = mode_by_id(catalog, mode_id)
    if not mode:
        raise HTTPException(status_code=400, detail="未知部署预设")
    # Mode is a compatibility preset for these axes only. It never selects a store.
    axes = {
        key: getattr(request, key) or (mode[key] if request.mode else previous[key])
        for key in DEPLOYMENT_AXES
    }
    _, db_profile = load_or_create_profile(dirs["root"])
    storage_mode = resolve_storage_mode("", db_profile)
    remote = db_profile.get("remote") or {}
    existing_pg_url = str(remote.get("database_url") or "").strip()
    requested_pg_url = str(request.postgresUrl or request.postgres_url or "").strip()
    postgres_url = requested_pg_url or existing_pg_url
    requested_storage = request.databaseMode or storage_mode
    if requested_pg_url and request.databaseMode != "remote_postgresql":
        raise HTTPException(status_code=400, detail="数据库地址须随独立 PostgreSQL 存储选择提交")
    if requested_storage == "remote_postgresql" and not is_valid_remote_database_url(postgres_url):
        raise HTTPException(status_code=400, detail="PostgreSQL 需要有效的数据库连接地址")
    database_changed = requested_storage != storage_mode or (
        requested_storage == "remote_postgresql" and postgres_url != existing_pg_url
    )
    if database_changed:
        try:
            require_reconciled_mod_databases(os.environ.get("DATABASE_URL", ""), dirs["root"])
        except UnreconciledModDatabase as exc:
            raise HTTPException(
                status_code=409, detail={"code": "MIGRATION_REQUIRED", "message": str(exc)}
            ) from exc
        # No existing migration receipt proves backup and reconciliation. Never
        # detach a persisted store or reuse a target by just editing its profile.
        files = {
            path
            for directory in (dirs["root"], dirs["data"])
            for pattern in (
                "*.db",
                "*.db-wal",
                "*.sqlite",
                "*.sqlite-wal",
                "*.sqlite3",
                "*.sqlite3-wal",
            )
            for path in directory.glob(pattern)
        }
        for variable in ("DATABASE_URL", "XCAGI_DESKTOP_DATABASE_URL"):
            value = os.environ.get(variable, "")
            if value.startswith("sqlite"):
                database = make_url(value).database
                if database and database != ":memory:":
                    files.update(
                        (Path(database).expanduser(), Path(f"{database}-wal").expanduser())
                    )
        persisted = any(path.is_file() and path.stat().st_size for path in files)
        runtime_url = os.environ.get("DATABASE_URL", "")
        if (
            storage_mode == "remote_postgresql"
            or persisted
            or is_valid_remote_database_url(runtime_url)
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "MIGRATION_REQUIRED",
                    "message": "请先完成备份、受控迁移与独立数据核对；当前数据库及部署配置保持不变。",
                },
            )
        save_profile(
            dirs["root"],
            {
                "mode": "remote" if requested_storage == "remote_postgresql" else "local",
                "remote": {
                    "enabled": requested_storage == "remote_postgresql",
                    "database_url": postgres_url,
                },
            },
        )
    deployment_path, deployment_profile = save_deployment_profile(
        dirs["root"], mode_id, catalog, axes=axes
    )
    return {
        "success": True,
        "mode": deployment_profile["mode"],
        "modeDetail": mode,
        "deploymentProfilePath": str(deployment_path),
        "databaseProfilePath": str(dirs["root"] / "config" / "database.json"),
        "database": {
            "storageMode": requested_storage,
            "sqlitePath": str(dirs["data"] / "xcagi.db"),
            "postgresUrlRedacted": redact_database_url(postgres_url),
        },
        "effective": {**axes, "databaseMode": requested_storage},
        "syncPlan": None,
        "restartRequired": database_changed,
    }


def _resolve_db_recovery_status() -> dict[str, str | None]:
    """解析启动自检 + 自动恢复的状态，供前端/Electron 感知。

    `XCAGI_DESKTOP_DB_RECOVERY` 由 `configure_desktop_environment` 在启动时设置：
    - 未设置：未进入桌面模式或库健康（ok）
    - "corrupt_no_backup"：库损坏且无可用备份（严重，需提示用户）
    - "restored:{filename}"：库损坏但已从备份恢复（警告，需提示用户）
    """
    raw = (os.environ.get("XCAGI_DESKTOP_DB_RECOVERY") or "").strip()
    if not raw:
        return {"action": "ok", "detail": None}
    if raw.startswith("restored:"):
        return {"action": "restored", "detail": raw.split(":", 1)[1]}
    return {"action": raw, "detail": None}


def _resolve_last_backup(dirs: dict) -> dict[str, str | int | None]:
    """返回最近一次备份信息（路径/文件名/时间/大小），无备份时各字段为 None。"""
    try:
        from app.desktop_runtime.backup_scheduler import get_last_backup_info

        return get_last_backup_info(dirs["root"])
    except RECOVERABLE_ERRORS:
        return {"path": None, "filename": None, "timestamp": None, "size": None}


@router.get("/mobile-pairing-status")
def mobile_pairing_status(_user=Depends(get_logged_in_user)):
    """本机与手机的服务器中继绑定状态，供设置页「移动端连接」展示。

    与手机端「我的 → 服务」的状态文案（server_mode_label）用同一套词汇（服务器中继 / 已绑定），
    让用户在两端看到一致的连接状态，而不是只能靠出码页面猜测是否已连上。
    """
    try:
        from app.application.facades.mobile_relay_facade import cached_desktop_relay_payload

        relay = cached_desktop_relay_payload()
    except RECOVERABLE_ERRORS:
        relay = None
    if not relay:
        return {"paired": False, "mobileUsername": "", "lastRelaySyncAt": 0}
    return {
        "paired": bool(relay.get("paired")),
        "mobileUsername": str(relay.get("mobile_username") or ""),
        "lastRelaySyncAt": int(relay.get("last_relay_sync_at") or 0),
    }


@router.get("/models")
def list_models(_user=Depends(get_logged_in_user)):
    dirs = ensure_desktop_dirs(os.environ.get("XCAGI_DATA_DIR"))
    root = dirs["models"]
    models = []
    for path in root.glob("*/*"):
        if path.is_dir():
            models.append({"name": path.parent.name, "version": path.name, "path": str(path)})
    return {"models": models}


@router.post("/models/download")
def download_model_asset(request: DownloadModelRequest, _user=Depends(get_logged_in_user)):
    if not is_desktop_mode():
        raise HTTPException(status_code=409, detail="模型下载仅在桌面模式下可写入 userData")
    asset = ModelAsset(**request.model_dump())
    target = download_model(asset, data_dir=os.environ.get("XCAGI_DATA_DIR"))
    return {"success": True, "path": str(target)}


@router.post("/models/install-manifest")
def install_manifest(path: str, _user=Depends(get_logged_in_user)):
    if not is_desktop_mode():
        raise HTTPException(status_code=409, detail="模型下载仅在桌面模式下可写入 userData")
    dirs = ensure_desktop_dirs(os.environ.get("XCAGI_DATA_DIR"))
    try:
        manifest_path = resolve_under_allowed_dirs(
            path,
            [dirs["uploads"], dirs["cache"], dirs["models"]],
        )
    except UnsafeDownloadPathError as exc:
        raise HTTPException(
            status_code=400, detail="manifest path is outside desktop storage"
        ) from exc
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="manifest not found")
    targets = [
        str(target)
        for target in (
            download_model(asset, data_dir=os.environ.get("XCAGI_DATA_DIR"))
            for asset in load_manifest(manifest_path)
        )
    ]
    return {"success": True, "files": targets}


@router.post("/crash-report")
async def receive_crash_report(request: Request):
    """接收桌面端 Electron 进程崩溃报告（JSON 或 multipart minidump）。

    不要求登录——崩溃可能发生在用户登录之前。仅接受本机回环调用。存储到数据目录
    crash-reports/ 下，供后续诊断分析。
    """
    if not is_desktop_mode():
        raise HTTPException(status_code=409, detail="崩溃报告仅在桌面模式下可用")
    client_host = str(getattr(getattr(request, "client", None), "host", "") or "")
    if client_host not in {"127.0.0.1", "::1", "testclient"}:
        raise HTTPException(status_code=403, detail="崩溃报告只接受本机调用")

    dirs = ensure_desktop_dirs(os.environ.get("XCAGI_DATA_DIR"))
    crash_dir = dirs["root"] / "crash-reports"
    crash_dir.mkdir(parents=True, exist_ok=True)

    content_type = (request.headers.get("content-type") or "").lower()
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > _MAX_CRASH_DUMP_BYTES + 1024 * 1024:
                raise HTTPException(status_code=413, detail="崩溃报告过大")
        except ValueError:
            raise HTTPException(status_code=400, detail="Content-Length 无效") from None
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    report_id = uuid.uuid4().hex[:12]

    try:
        if "multipart/form-data" in content_type:
            saved: list[str] = []
            # The request form owns SpooledTemporaryFile instances for uploaded
            # dumps. Its async context manager closes every upload on success and
            # on validation errors, preventing descriptor leaks in the long-lived
            # desktop backend.
            async with request.form() as form:
                for field_name in form:
                    field = form[field_name]
                    filename = str(getattr(field, "filename", "") or "").strip()
                    reader = getattr(field, "read", None)
                    if not filename or not callable(reader):
                        continue
                    content = await reader()
                    if len(content) > _MAX_CRASH_DUMP_BYTES:
                        raise HTTPException(status_code=413, detail="崩溃转储超过 20 MB")
                    ext = Path(filename).suffix.lower()
                    if ext not in _ALLOWED_CRASH_SUFFIXES:
                        ext = ".bin"
                    target = crash_dir / f"crash-{ts}-{report_id}-{len(saved)}{ext}"
                    target.write_bytes(content)
                    saved.append(target.name)
            if not saved:
                raise HTTPException(status_code=400, detail="未收到崩溃转储文件")
            return JSONResponse({"saved": True, "files": saved})

        if "application/json" not in content_type:
            raise HTTPException(status_code=415, detail="仅支持 JSON 或 multipart 崩溃报告")
        body = await request.body()
        if len(body) > _MAX_CRASH_JSON_BYTES:
            raise HTTPException(status_code=413, detail="JSON 崩溃报告超过 1 MB")
        target = crash_dir / f"crash-{ts}-{report_id}.json"
        target.write_bytes(body)
        return JSONResponse({"saved": True, "file": target.name})
    except ClientDisconnect:
        # Electron 在退出/更新/网络抖动时会主动断开上传；这是客户端取消，
        # 不是服务端异常。吞掉可避免 ASGI 记录整段 ClientDisconnect 栈。
        logger.info("crash report upload aborted by client before body completed")
        return Response(status_code=204)


@router.get("/support-bundle")
def download_support_bundle(request: Request, _user=Depends(get_logged_in_user)):
    """ZIP：环境摘要 + 近期后端日志节选（不含数据库正文）。仅桌面模式；需登录。"""
    if not is_desktop_mode():
        raise HTTPException(status_code=409, detail="诊断包仅在桌面模式下可用")
    try:
        raw = build_support_bundle_zip(fastapi_version=getattr(request.app, "version", "unknown"))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    buf = BytesIO(raw)
    buf.seek(0)
    fname = f"xcagi-support-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.zip"
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
