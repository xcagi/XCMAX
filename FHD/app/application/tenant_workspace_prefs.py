"""租户 / 会话级工作区偏好（跨设备同步 SSOT）。"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from typing import Any

from fastapi import Request

from app.infrastructure.auth.dependencies import resolve_session_user, session_id_from_request
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

WORKSPACE_PREFS_KEY = "workspace_prefs"
WORKSPACE_PREFS_REVISION_KEY = "_revision"
ENTERPRISE_LEVEL_KEY = "enterprise_intelligence_level"
ENTERPRISE_MODEL_KEY = "enterprise_model"


@contextmanager
def _workspace_base_db_scope():
    """Preferences are host-owned even when a mobile or Mod route is active.

    Only the preference DB operation is routed to the host. Restore the Mod
    context immediately so downstream enterprise business reads keep their
    original scope and authorization decisions.
    """
    from app.request_active_mod_ctx import (
        reset_request_active_mod_id,
        set_request_active_mod_id,
    )

    token = set_request_active_mod_id("")
    try:
        yield
    finally:
        reset_request_active_mod_id(token)


class WorkspacePrefsVersionConflict(ValueError):
    """The client edited a stale workspace snapshot; reload before retrying."""


class WorkspacePrefsScopeConflict(ValueError):
    """The persisted account relationship no longer authorizes this snapshot."""


def workspace_prefs_revision(value: dict[str, Any]) -> int:
    """Unversioned legacy preferences begin at revision zero."""
    revision = value.get(WORKSPACE_PREFS_REVISION_KEY, 0)
    if type(revision) is not int or revision < 0:
        raise ValueError("Invalid persisted workspace preferences revision")
    return revision


ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "selected_industry_id",
        "industry_mod_id",
        "workflow_ai_employees",
        "product_flow_completed",
        "host_pack_acknowledged",
        "onboarding_completed_at",
        "onboarding_seed_done",
        "onboarding_ai_demo_done",
        ENTERPRISE_LEVEL_KEY,
        ENTERPRISE_MODEL_KEY,
    }
)


def _safe_positive_int(raw: Any) -> int | None:
    try:
        if raw is None:
            return None
        text = str(raw).strip()
        if not text:
            return None
        val = int(text)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def resolve_workspace_owner_id(request: Request, user: Any) -> str | None:
    """优先 tenant 维度；无 tenant 时回退 session 用户维度。"""
    sid = session_id_from_request(request)
    meta: dict[str, Any] = {}
    if sid and user is not None:
        try:
            from app.application.session_account_meta import enrich_session_meta_with_tenant

            meta = enrich_session_meta_with_tenant(sid, user)
        except RECOVERABLE_ERRORS:
            logger.exception("resolve_workspace_owner_id enrich failed")

    tid = _safe_positive_int(meta.get("tenant_id"))
    if tid is not None:
        return f"tenant:{tid}"

    uid = _safe_positive_int(getattr(user, "id", None) if user is not None else None)
    if uid is None:
        uid = _safe_positive_int(meta.get("local_user_id"))
    if uid is not None:
        return f"session:{uid}"
    return None


def session_workspace_owner_id(request: Request) -> str | None:
    user = resolve_session_user(request)
    return resolve_workspace_owner_id(request, user) if user is not None else None


def get_workspace_prefs(owner_id: str, *, strict: bool = False) -> dict[str, Any]:
    owner = str(owner_id or "").strip()
    if not owner:
        return {}
    try:
        from app.domain.shared_services.user_preference_service import get_user_preference_service

        with _workspace_base_db_scope():
            raw = get_user_preference_service().get_preference(owner, WORKSPACE_PREFS_KEY)
        if not raw:
            return {}
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
        if strict:
            raise ValueError("Workspace preferences must contain a JSON object")
        return {}
    except RECOVERABLE_ERRORS:
        if strict:
            raise
        logger.exception("get_workspace_prefs failed owner=%s", owner)
        return {}


def enterprise_intelligence_scope(user: Any) -> tuple[str, bool] | None:
    """Only an active enterprise's authenticated members may read its mode."""
    from app.db.models.tenant import Tenant
    from app.db.models.user import User
    from app.db.session import get_host_db

    tid = _safe_positive_int(getattr(user, "tenant_id", None))
    if tid is None or getattr(user, "role", None) == "admin":
        return None
    with get_host_db() as db:
        tenant = (
            db.query(Tenant.owner_user_id)
            .join(User, User.id == Tenant.owner_user_id)
            .filter(
                Tenant.id == tid,
                Tenant.is_active.is_(True),
                User.is_active.is_(True),
                User.tenant_id == tid,
                User.tier == "enterprise",
            )
            .one_or_none()
        )
    return (f"tenant:{tid}", tenant.owner_user_id == user.id) if tenant is not None else None


def _life_principal(db, actor_id: int, *, lock: bool = False):
    """Resolve the current account relationship from host SQL, never session hints."""
    from sqlalchemy import select

    from app.db.models.tenant import Tenant
    from app.db.models.user import User

    def read(model, identifier):
        query = select(model).where(model.id == identifier)
        return db.scalar(query.with_for_update() if lock else query)

    actor = read(User, actor_id)
    if actor is None or not actor.is_active:
        raise ValueError("life_actor_unavailable")
    if actor.role in {"admin", "superadmin"} or actor.tier == "admin":
        return None, None  # The existing management Life Runtime owns its identity.
    if actor.tenant_id is None:
        if actor.created_by is not None:
            # Legacy created accounts can keep reading their own preferences,
            # but an absent company binding cannot create a second life.
            return None, None
        return actor, None
    tenant = read(Tenant, actor.tenant_id)
    owner = read(User, tenant.owner_user_id) if tenant and tenant.owner_user_id else None
    if (
        tenant is None
        or not tenant.is_active
        or owner is None
        or not owner.is_active
        or owner.tenant_id != tenant.id
    ):
        raise ValueError("life_enterprise_owner_unavailable")
    return owner, tenant


def workspace_life_identity(actor_id: int) -> dict[str, Any] | None:
    """Bind one identity in the existing backed-up host preference table.

    The reserved namespace is not editable through user preference APIs. Both
    creation and personal-to-enterprise binding use the existing SQL write lock;
    relationship checks run again under that transaction before returning data.
    """
    from sqlalchemy import select

    from app.db.models import UserPreference
    from app.db.session import get_host_db
    from app.domain.identity import LIFE_IDENTITY_KEY, LIFE_IDENTITY_OWNER_PREFIX, LifeIdentity
    from app.domain.shared_services.user_preference_service import _lock_preference_write

    if type(actor_id) is not int or actor_id <= 0:
        raise ValueError("life_actor_unavailable")
    with get_host_db() as db:
        principal, _ = _life_principal(db, actor_id)
        if principal is None:
            return None
        principal_id = principal.id
    storage_owner = f"{LIFE_IDENTITY_OWNER_PREFIX}{principal_id}"
    with get_host_db() as db:
        _lock_preference_write(db, storage_owner, LIFE_IDENTITY_KEY)
        principal, tenant = _life_principal(db, actor_id, lock=True)
        if principal is None or principal.id != principal_id:
            raise ValueError("life_principal_changed")
        if tenant is not None:
            # Tenant's locked row serializes this pointer even if its owner is
            # concurrently replaced. The account record remains the only identity.
            tenant_key = f"identity:tenant:{tenant.id}"
            reference = db.scalar(
                select(UserPreference).where(
                    UserPreference.user_id == tenant_key,
                    UserPreference.preference_key == "life_owner",
                )
            )
            if reference is not None and reference.preference_value != str(principal_id):
                raise ValueError("life_enterprise_owner_changed")
            if reference is None:
                db.add(
                    UserPreference(
                        user_id=tenant_key,
                        preference_key="life_owner",
                        preference_value=str(principal_id),
                    )
                )
        row = db.scalar(
            select(UserPreference).where(
                UserPreference.user_id == storage_owner,
                UserPreference.preference_key == LIFE_IDENTITY_KEY,
            )
        )
        identity = (
            LifeIdentity.model_validate_json(row.preference_value)
            if row is not None
            else LifeIdentity(owner_user_id=principal_id, tenant_id=tenant.id if tenant else None)
        ).bind(principal_id, tenant.id if tenant else None)
        encoded = identity.model_dump_json()
        if row is None:
            db.add(
                UserPreference(
                    user_id=storage_owner,
                    preference_key=LIFE_IDENTITY_KEY,
                    preference_value=encoded,
                )
            )
        elif row.preference_value != encoded:
            row.preference_value = encoded
        return identity.model_dump(mode="json")


def enterprise_autonomy_facts(actor_id: int, prefs: dict[str, Any]) -> dict[str, Any]:
    """Company rights come from its owner; member memberships do not change them."""
    from app.application.tenant_subscription_app_service import subscription_status_for_user
    from app.db.session import get_host_db
    from app.domain.identity import autonomy_facts
    from app.infrastructure.billing.saas_plans import plan_by_id

    with get_host_db() as db:
        owner, tenant = _life_principal(db, actor_id)
        if owner is None or tenant is None:
            raise ValueError("life_enterprise_owner_unavailable")
        owner_id = owner.id
    license_state = subscription_status_for_user(owner_id)
    plan = plan_by_id(str(license_state.get("plan_id") or "")) or {}
    active = license_state.get("active") is True and (
        license_state.get("reason") == "trial"
        or (
            license_state.get("reason") == "paid_plan"
            and plan.get("license_type") in {"permanent", "trial"}
        )
    )
    return autonomy_facts(
        # Session tier strings neither prove a locked contract nor its validity.
        membership=None,
        enterprise_active=active,
        execution_level=workspace_intelligence_level(prefs),
    )


def workspace_membership_binding(
    actor_id: int, snapshot: dict[str, Any] | None = None
) -> tuple[str, int] | None:
    """Use the life owner's live SQL session, never a member's or browser's tier."""
    from sqlalchemy import select

    from app.db.models.user import Session as UserSession
    from app.db.session import get_host_db
    from app.infrastructure.session.session_manager import session_has_expired
    from app.utils.time import utc_now_naive

    now = utc_now_naive()
    with get_host_db() as db:
        owner, tenant = _life_principal(db, actor_id)
        if snapshot is not None:
            identity = snapshot.get("life_identity") or {}
            if (
                owner is None
                or tenant is None
                or owner.tier != "enterprise"
                or snapshot.get("owner_id") != f"tenant:{tenant.id}"
                or identity.get("owner_user_id") != owner.id
                or identity.get("tenant_id") != tenant.id
                or snapshot.get("editable") != (owner.id == actor_id)
            ):
                raise WorkspacePrefsScopeConflict("workspace_prefs_owner_changed")
        if owner is None or not owner.market_user_id:
            return None
        row = db.scalar(
            select(UserSession)
            .where(
                UserSession.user_id == owner.id,
                UserSession.market_user_id == owner.market_user_id,
                UserSession.expires_at > now,
                UserSession.verified_trial_expires_at.is_(None)
                | (UserSession.verified_trial_expires_at > now),
                UserSession.impersonating_market_user_id.is_(None),
                UserSession.market_is_admin.is_(False),
                UserSession.market_access_token.isnot(None),
                UserSession.market_access_token != "",
            )
            .order_by(UserSession.id.desc())
            .limit(1)
        )
        if row is None or session_has_expired(db, row):
            return None
        token = str(row.market_access_token or "").strip()
        return (token, owner.market_user_id) if token else None


def enforce_autonomy_for_actor(actor_id: int, *, required_level: int = 4) -> None:
    """Admit new background AI work; manual tasks retain their original gates.

    Call this at a server-owned trigger, before model calls or task publication.
    Request payloads and ordinary model protocol qualifications cannot certify L4+.
    """
    if type(required_level) is not int or not 4 <= required_level <= 6:
        raise ValueError("autonomy_level_invalid")
    identity = workspace_life_identity(actor_id)
    if identity is None or identity["tenant_id"] is None:
        raise ValueError("autonomy_enterprise_identity_required")
    prefs = get_workspace_prefs(f"tenant:{identity['tenant_id']}", strict=True)
    facts = enterprise_autonomy_facts(actor_id, prefs)
    if (facts["execution_autonomy_level"] or 0) < required_level:
        raise ValueError("autonomy_level_not_enabled")
    if facts["entitled_autonomy_level"] < required_level:
        raise ValueError("enterprise_license_inactive")
    verified = facts["verified_autonomy_level"]
    if type(verified) is not int or verified < required_level:
        raise ValueError("independent_certification_missing")


def workspace_intelligence_level(prefs: dict[str, Any]) -> int | None:
    level = prefs.get(ENTERPRISE_LEVEL_KEY)
    if level is not None and (type(level) is not int or not 1 <= level <= 6):
        raise ValueError("Invalid persisted enterprise intelligence level")
    return level


def workspace_model_choice(prefs: dict[str, Any]) -> tuple[str, str, str] | None:
    value = prefs.get(ENTERPRISE_MODEL_KEY)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Invalid persisted enterprise model")
    provider, model, key_source = (value.get(key) for key in ("provider", "model", "key_source"))
    if not (
        isinstance(provider, str)
        and provider
        and isinstance(model, str)
        and model
        and isinstance(key_source, str)
        and key_source
    ):
        raise ValueError("Invalid persisted enterprise model")
    return provider, model, key_source


def enterprise_model_for_actor(actor_id: str) -> tuple[str, str, str] | None:
    """Read the actor's current tenant choice, including when no HTTP context exists."""
    from app.db.models.user import User
    from app.db.session import get_host_db

    with get_host_db() as db:
        actor = db.get(User, int(actor_id))
        scope = enterprise_intelligence_scope(actor) if actor and actor.is_active else None
    return workspace_model_choice(get_workspace_prefs(scope[0], strict=True)) if scope else None


_OWNER_PREF_PREFIX = "user_pref:"


def get_owner_preferences(owner_id: str) -> dict[str, str]:
    """设置页等零散键值偏好，与工作区偏好同库、按工作区归属隔离。"""
    from app.domain.shared_services.user_preference_service import get_user_preference_service

    with _workspace_base_db_scope():
        rows = get_user_preference_service().get_all_preferences(owner_id)
    n = len(_OWNER_PREF_PREFIX)
    return {k[n:]: v for k, v in rows.items() if k.startswith(_OWNER_PREF_PREFIX)}


def set_owner_preference(owner_id: str, key: str, value: str) -> None:
    from app.domain.shared_services.user_preference_service import get_user_preference_service

    with _workspace_base_db_scope():
        get_user_preference_service().set_preference(owner_id, _OWNER_PREF_PREFIX + key, value)


def delete_owner_preference(owner_id: str, key: str) -> bool:
    from app.domain.shared_services.user_preference_service import get_user_preference_service

    with _workspace_base_db_scope():
        return get_user_preference_service().delete_preference(owner_id, _OWNER_PREF_PREFIX + key)


def workspace_owner_id_from_user(user: Any) -> str | None:
    """Resolve the persisted workspace owner for a DB-backed user object."""
    tid = _safe_positive_int(getattr(user, "tenant_id", None) if user is not None else None)
    if tid is not None:
        return f"tenant:{tid}"
    uid = _safe_positive_int(getattr(user, "id", None) if user is not None else None)
    if uid is not None:
        return f"session:{uid}"
    return None


def _industry_mod_id_for_workspace(industry_id: str, explicit_mod_id: str = "") -> str:
    iid = str(industry_id or "").strip()
    mid = str(explicit_mod_id or "").strip()
    if mid or not iid:
        return mid
    try:
        from app.mod_sdk.industry_seed import industry_mod_id_for

        mid = str(industry_mod_id_for(iid) or "").strip()
        if mid:
            return mid
    except RECOVERABLE_ERRORS:
        logger.exception("industry_mod_id_for failed for industry=%s", iid)
    try:
        from app.mod_sdk.industry_mod_aliases import canonical_mod_id_for_industry

        return str(canonical_mod_id_for_industry(iid) or "").strip()
    except RECOVERABLE_ERRORS:
        logger.exception("canonical_mod_id_for_industry failed for industry=%s", iid)
        return ""


def patch_workspace_prefs(
    owner_id: str,
    partial: dict[str, Any],
    *,
    expected_revision: int | None = None,
    enterprise_actor_id: int | None = None,
) -> dict[str, Any]:
    """Merge fields atomically; optional revision token fences stale clients."""
    if expected_revision is not None and (
        type(expected_revision) is not int or expected_revision < 0
    ):
        raise ValueError("Invalid expected workspace preferences revision")
    owner = str(owner_id or "").strip()
    if not owner:
        return {}
    from app.domain.shared_services.user_preference_service import get_user_preference_service

    def authorize(db) -> None:
        from sqlalchemy import select

        from app.db.models.tenant import Tenant
        from app.db.models.user import User
        from app.domain.identity import LIFE_IDENTITY_KEY, LIFE_IDENTITY_OWNER_PREFIX
        from app.domain.shared_services.user_preference_service import _lock_preference_write

        # Share the life binding's account lock before locking the actor/tenant.
        # SQLite already holds the original preference writer reservation.
        if db.get_bind().dialect.name == "postgresql":
            _lock_preference_write(
                db, f"{LIFE_IDENTITY_OWNER_PREFIX}{enterprise_actor_id}", LIFE_IDENTITY_KEY
            )
        actor = db.scalar(select(User).where(User.id == enterprise_actor_id).with_for_update())
        if (
            actor is None
            or not actor.is_active
            or actor.tier != "enterprise"
            or actor.role in {"admin", "superadmin"}
            or actor.tenant_id is None
            or owner != f"tenant:{actor.tenant_id}"
        ):
            raise WorkspacePrefsScopeConflict("workspace_prefs_actor_changed")
        tenant = db.scalar(select(Tenant).where(Tenant.id == actor.tenant_id).with_for_update())
        if tenant is None or not tenant.is_active or tenant.owner_user_id != actor.id:
            raise WorkspacePrefsScopeConflict("workspace_prefs_owner_changed")

    def merge(raw: str | None) -> str:
        current = json.loads(raw) if raw is not None else {}
        if not isinstance(current, dict):
            raise ValueError("Workspace preferences must contain a JSON object")
        revision = workspace_prefs_revision(current)
        if expected_revision is not None and expected_revision != revision:
            raise WorkspacePrefsVersionConflict(
                f"workspace_prefs_version_conflict expected={expected_revision} actual={revision}"
            )
        merged = dict(current)

        for key, value in (partial or {}).items():
            if key not in ALLOWED_TOP_LEVEL_KEYS:
                continue
            if key == "workflow_ai_employees" and isinstance(value, dict):
                wae = dict(merged.get("workflow_ai_employees") or {})
                for emp_id, enabled in value.items():
                    eid = str(emp_id or "").strip()
                    if eid and isinstance(enabled, bool):
                        wae[eid] = enabled
                merged["workflow_ai_employees"] = wae
            else:
                merged[key] = value

        merged[WORKSPACE_PREFS_REVISION_KEY] = revision + 1
        return json.dumps(merged, ensure_ascii=False)

    with _workspace_base_db_scope():
        validation = {"validate": authorize} if enterprise_actor_id is not None else {}
        saved = get_user_preference_service().mutate_preference(
            owner, WORKSPACE_PREFS_KEY, merge, **validation
        )
    prefs = json.loads(saved)
    if not isinstance(prefs, dict):
        raise ValueError("Workspace preferences must contain a JSON object")
    return prefs


def bind_selected_industry_for_user(
    user: Any,
    industry_id: str,
    *,
    industry_mod_id: str = "",
    owner_id: str | None = None,
    persist_workspace_prefs: bool = True,
) -> dict[str, Any]:
    """Bind industry to User SSOT; optionally skip a redundant preference write."""
    iid = str(industry_id or "").strip()
    if not iid or user is None:
        return {}
    resolved_owner = str(owner_id or "").strip() or workspace_owner_id_from_user(user)
    uid = _safe_positive_int(getattr(user, "id", None))
    try:
        if uid is not None:
            from app.db.models.user import User
            from app.db.session import get_db
            from app.domain.app_pure.entitled_industries_init import (
                init_entitled_industries_for_user,
            )

            with _workspace_base_db_scope(), get_db() as db:
                db_user = db.query(User).filter(User.id == uid).first()
                if db_user is not None:
                    db_user.industry_id = iid
                    tier = str(getattr(db_user, "tier", "") or "personal").strip().lower()
                    db_user.entitled_industries = init_entitled_industries_for_user(tier, iid)
                    db.commit()
                    resolved_owner = resolved_owner or workspace_owner_id_from_user(db_user)
    except RECOVERABLE_ERRORS:
        logger.exception("bind_selected_industry_for_user user update failed uid=%s", uid)

    if not resolved_owner:
        return {}
    if not persist_workspace_prefs:
        # Caller already completed the guarded workspace preference write.
        # Reapplying it would increment its revision twice.
        return get_workspace_prefs(resolved_owner)
    partial: dict[str, Any] = {"selected_industry_id": iid}
    mid = _industry_mod_id_for_workspace(iid, industry_mod_id)
    if mid:
        partial["industry_mod_id"] = mid
    return patch_workspace_prefs(resolved_owner, partial)


def bind_selected_industry_for_username(
    username: str,
    industry_id: str,
    *,
    industry_mod_id: str = "",
) -> dict[str, Any]:
    """Registration helper: bind industry for the newly created local user."""
    uname = str(username or "").strip()
    iid = str(industry_id or "").strip()
    if not uname or not iid:
        return {}
    try:
        from app.db.models.user import User
        from app.db.session import get_db

        with _workspace_base_db_scope(), get_db() as db:
            user = db.query(User).filter(User.username == uname).first()
            if user is None:
                return {}
            return bind_selected_industry_for_user(
                user,
                iid,
                industry_mod_id=industry_mod_id,
                owner_id=workspace_owner_id_from_user(user),
            )
    except RECOVERABLE_ERRORS:
        logger.exception("bind_selected_industry_for_username failed username=%s", uname)
        return {}


def get_selected_industry_id(owner_id: str | None) -> str | None:
    if not owner_id:
        return None
    prefs = get_workspace_prefs(owner_id)
    raw = prefs.get("selected_industry_id")
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def save_selected_industry(
    owner_id: str, industry_id: str, *, industry_mod_id: str = ""
) -> dict[str, Any]:
    """保存选中的行业 id（已废弃，no-op）。

    行业上下文现由 IndustryContextMiddleware 每请求从 User.industry_id 注入，
    不再持久化到 workspace_prefs。此函数保留仅为向后兼容，调用时发出
    DeprecationWarning，不再写入存储，返回空 dict。
    """
    import warnings

    warnings.warn(
        "tenant_workspace_prefs.save_selected_industry is deprecated and is now a no-op; "
        "industry context is injected per-request from User.industry_id.",
        DeprecationWarning,
        stacklevel=2,
    )
    logger.debug(
        "save_selected_industry(owner=%s, industry=%s) called but is now a no-op (readonly SSOT)",
        owner_id,
        industry_id,
    )
    return {}


__all__ = [
    "WORKSPACE_PREFS_KEY",
    "WORKSPACE_PREFS_REVISION_KEY",
    "WorkspacePrefsVersionConflict",
    "workspace_prefs_revision",
    "bind_selected_industry_for_user",
    "bind_selected_industry_for_username",
    "get_selected_industry_id",
    "get_workspace_prefs",
    "patch_workspace_prefs",
    "resolve_workspace_owner_id",
    "save_selected_industry",
    "workspace_owner_id_from_user",
]
