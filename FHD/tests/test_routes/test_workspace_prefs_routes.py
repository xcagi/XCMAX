from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.fastapi_routes.workspace_prefs_routes import (
    WorkspacePrefsPatch,
    patch_workspace_prefs_endpoint,
    router,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_intelligence_level_stays_with_authenticated_company(trusted_actor, monkeypatch):
    from app.application.agent_runtime import configuration
    from app.application.tenant_workspace_prefs import enterprise_model_for_actor
    from app.db.models.tenant import Tenant
    from app.fastapi_routes.xcagi_compat_chat_helpers import (
        _runtime_context_with_authenticated_actor,
    )

    alice = trusted_actor(tenant_id=41)
    member = trusted_actor(tenant_id=41, tier="personal")
    bob = trusted_actor(tenant_id=42)
    with alice.factory.begin() as db:
        db.add_all(
            [
                Tenant(
                    id=41,
                    code="test-enterprise-a",
                    owner_user_id=alice.user_id,
                    plan_id="saas-permanent-standard",
                ),
                Tenant(
                    id=42,
                    code="test-enterprise-b",
                    owner_user_id=bob.user_id,
                    plan_id="saas-permanent-standard",
                ),
            ]
        )
    app = FastAPI()
    app.include_router(router)
    endpoint = "/api/workspace/intelligence"
    with TestClient(app) as client:
        a = client.get(endpoint, headers=alice.headers).json()
        b = client.get(endpoint, headers=bob.headers).json()
        update = {
            "level": 2,
            "expected_owner_id": a["owner_id"],
            "expected_revision": a["revision"],
        }
        assert client.put(endpoint, headers=member.headers, json=update).status_code == 403
        assert client.put(endpoint, headers=bob.headers, json=update).status_code == 409
        assert client.put(endpoint, headers=alice.headers, json=update).json()["level"] == 2
        assert client.put(endpoint, headers=alice.headers, json=update).status_code == 409
        assert client.get(endpoint, headers=bob.headers).json() == b
        assert client.get(endpoint, headers=member.headers).json()["level"] == 2
        assert client.get(endpoint, headers=member.headers).json()["editable"] is False
        update_b = {
            "level": 5,
            "expected_owner_id": b["owner_id"],
            "expected_revision": b["revision"],
        }
        assert client.put(endpoint, headers=bob.headers, json=update_b).json()["level"] == 5
        assert client.get(endpoint, headers=alice.headers).json()["level"] == 2

        monkeypatch.delenv("XCAGI_AGENT_RUNTIME_CONFIG", raising=False)
        model_url = "/api/workspace/model"
        choice = {key: update[key] for key in ("expected_owner_id", "expected_revision")}
        choice.update(expected_revision=1, provider="litellm", model="team-model")
        preflight = MagicMock(
            side_effect=configuration.RuntimeSetupError("unsupported", "模型不可用")
        )
        monkeypatch.setattr(configuration, "validate_account_model_choice", preflight)
        assert client.put(model_url, headers=member.headers, json=choice).status_code == 403
        assert client.put(model_url, headers=bob.headers, json=choice).status_code == 409
        assert client.put(model_url, headers=alice.headers, json=choice).status_code == 422
        assert client.get(model_url, headers=alice.headers).json()["model"] is None
        preflight.side_effect = None
        preflight.return_value = "platform"
        saved = client.put(model_url, headers=alice.headers, json=choice).json()
        preflight.assert_called_with(str(alice.user_id), ("litellm", "team-model"))
        assert client.get(model_url, headers=member.headers).json() == {**saved, "editable": False}
        assert enterprise_model_for_actor(str(member.user_id)) == (
            "litellm",
            "team-model",
            "platform",
        )
        assert enterprise_model_for_actor(str(bob.user_id)) is None
        choice.update(expected_revision=saved["revision"], provider=None, model=None)
        assert client.put(model_url, headers=alice.headers, json=choice).status_code == 200
        assert enterprise_model_for_actor(str(member.user_id)) is None

    forged = {"tenant_id": 42, "execution_autonomy_level": 6}
    assert (
        _runtime_context_with_authenticated_actor(alice.request, forged)["execution_autonomy_level"]
        == 2
    )
    assert (
        _runtime_context_with_authenticated_actor(bob.request, {})["execution_autonomy_level"] == 5
    )


def test_company_life_identity_and_level_facts_are_not_member_or_model_claims(trusted_actor):
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession

    owner = trusted_actor(tenant_id=83)
    member = trusted_actor(tenant_id=83, tier="personal")
    other = trusted_actor(tenant_id=84)
    with owner.factory.begin() as db:
        db.add_all(
            [
                Tenant(
                    id=83,
                    code="life-a",
                    owner_user_id=owner.user_id,
                    plan_id="saas-permanent-standard",
                ),
                Tenant(
                    id=84,
                    code="life-b",
                    owner_user_id=other.user_id,
                    plan_id="saas-permanent-standard",
                ),
            ]
        )
        db.get(UserSession, owner.session_row_id).market_membership_tier = "free"
        db.get(UserSession, member.session_row_id).market_membership_tier = "l6"
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as desktop, TestClient(app) as mobile:
        first = desktop.get("/api/workspace/intelligence", headers=owner.headers).json()
        shared = mobile.get("/api/workspace/intelligence", headers=member.headers).json()
        assert first["life_identity"] == shared["life_identity"]
        assert first["life_identity"]["owner_user_id"] == owner.user_id
        assert first["life_identity"]["tenant_id"] == 83
        assert first["subscription_level"] is shared["subscription_level"] is None
        assert first["entitled_autonomy_level"] == 6
        assert first["verified_autonomy_level"] is None
        assert first["execution_autonomy_level"] is None
        changed = desktop.put(
            "/api/workspace/intelligence",
            headers=owner.headers,
            json={
                "level": 6,
                "expected_owner_id": first["owner_id"],
                "expected_revision": first["revision"],
            },
        )
        assert changed.status_code == 200
        saved = changed.json()
        assert saved["life_identity"] == first["life_identity"]
        assert saved["entitled_autonomy_level"] == saved["execution_autonomy_level"] == 6
        assert saved["verified_autonomy_level"] is None
        assert saved["autonomy_activation"] == "blocked"
        assert saved["autonomy_block_reason"] == "independent_certification_missing"
        denied = desktop.put(
            "/api/workspace/intelligence",
            headers=owner.headers,
            json={
                "level": 6,
                "expected_owner_id": first["owner_id"],
                "expected_revision": saved["revision"],
                "verified_autonomy_level": 6,
            },
        )
        assert denied.status_code == 422
        assert (
            mobile.get("/api/workspace/intelligence", headers=member.headers).json()[
                "life_identity"
            ]
            == first["life_identity"]
        )
        other_life = desktop.get("/api/workspace/intelligence", headers=other.headers).json()
        assert other_life["life_identity"]["life_id"] != first["life_identity"]["life_id"]


def test_member_reads_only_life_owners_current_membership_contract(trusted_actor, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.fastapi_routes import market_account
    from app.utils.time import utc_now_naive

    owner = trusted_actor(tenant_id=85)
    member = trusted_actor(tenant_id=85, tier="personal")
    with owner.factory.begin() as db:
        db.add(
            Tenant(
                id=85,
                code="membership-life",
                owner_user_id=owner.user_id,
                plan_id="saas-permanent-standard",
            )
        )
        for actor, market_id, token in ((owner, 901, "owner-token"), (member, 902, "member-token")):
            db.get(User, actor.user_id).market_user_id = market_id
            session = db.get(UserSession, actor.session_row_id)
            session.market_user_id, session.market_access_token = market_id, token
    now = datetime.now(UTC)
    proxy = AsyncMock(
        return_value={
            "membership": {
                "subscription_level": 3,
                "contract_version": "xcagi.membership.v1",
                "authorization_status": "active",
                "owner_user_id": 901,
                "source_order_id": "original-order",
                "valid_from": (now - timedelta(days=1)).isoformat(),
                "valid_until": (now + timedelta(days=29)).isoformat(),
            }
        }
    )
    monkeypatch.setattr(market_account, "_proxy_json", proxy)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        url = "/api/workspace/intelligence"
        snapshot = client.get(url, headers=member.headers).json()
        assert snapshot["subscription_level"] == 3
        assert snapshot["entitled_autonomy_level"] == 6
        assert snapshot["verified_autonomy_level"] is None
        assert proxy.call_args.kwargs["authorization"] == "owner-token"
        with owner.factory.begin() as db:
            # Keep the caller live; an expired owner token must not be replaced
            # by the member's otherwise valid higher membership.
            db.get(UserSession, owner.session_row_id).expires_at = utc_now_naive() - timedelta(
                seconds=1
            )
        proxy.reset_mock()
        unavailable = client.get(url, headers=member.headers).json()
        assert unavailable["subscription_level"] is None
        assert unavailable["entitled_autonomy_level"] == 6
        assert unavailable["life_identity"] == snapshot["life_identity"]
        proxy.assert_not_called()


@pytest.mark.parametrize("endpoint", ["intelligence", "model"])
@pytest.mark.parametrize("change", ["owner_transfer", "actor_moves", "actor_disabled"])
def test_enterprise_preference_write_rechecks_scope_inside_transaction(
    trusted_actor, monkeypatch, endpoint, change
):
    from app.application.tenant_workspace_prefs import get_workspace_prefs, patch_workspace_prefs
    from app.db.models.tenant import Tenant
    from app.db.models.user import User
    from app.fastapi_routes import workspace_prefs_routes as routes

    owner = trusted_actor(tenant_id=86)
    successor = trusted_actor(tenant_id=86)
    other = trusted_actor(tenant_id=87)
    with owner.factory.begin() as db:
        db.add_all(
            [
                Tenant(
                    id=86,
                    code="write-a",
                    owner_user_id=owner.user_id,
                    plan_id="saas-permanent-standard",
                ),
                Tenant(
                    id=87,
                    code="write-b",
                    owner_user_id=other.user_id,
                    plan_id="saas-permanent-standard",
                ),
            ]
        )
    stored = patch_workspace_prefs("tenant:86", {"enterprise_intelligence_level": 2})
    original_patch = routes.patch_workspace_prefs

    def change_after_route_check(*args, **kwargs):
        with owner.factory.begin() as db:
            if change == "actor_disabled":
                db.get(User, owner.user_id).is_active = False
            else:
                db.get(Tenant, 86).owner_user_id = successor.user_id
                if change == "actor_moves":
                    db.get(User, owner.user_id).tenant_id = 87
        return original_patch(*args, **kwargs)

    monkeypatch.setattr(routes, "patch_workspace_prefs", change_after_route_check)
    monkeypatch.delenv("XCAGI_AGENT_RUNTIME_CONFIG", raising=False)
    body = {"expected_owner_id": "tenant:86", "expected_revision": stored["_revision"]}
    body.update({"level": 6} if endpoint == "intelligence" else {"provider": None, "model": None})
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        denied = client.put(f"/api/workspace/{endpoint}", headers=owner.headers, json=body)
    assert denied.status_code == 409
    # The route's precheck succeeded, but the actual SQL transaction must not
    # write a value or increment its revision after ownership was revoked.
    assert get_workspace_prefs("tenant:86", strict=True) == stored
    assert get_workspace_prefs("tenant:87", strict=True) == {}


@pytest.mark.parametrize(
    "change", ["owner_transfer", "member_moves", "market_rebind", "owner_token_revoked"]
)
def test_membership_await_cannot_return_mixed_account_facts(trusted_actor, monkeypatch, change):
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.fastapi_routes import market_account

    owner = trusted_actor(tenant_id=88)
    member = trusted_actor(tenant_id=88, tier="personal")
    successor = trusted_actor(tenant_id=88)
    other = trusted_actor(tenant_id=89)
    with owner.factory.begin() as db:
        db.add_all(
            [
                Tenant(
                    id=88,
                    code="await-a",
                    owner_user_id=owner.user_id,
                    plan_id="saas-permanent-standard",
                ),
                Tenant(
                    id=89,
                    code="await-b",
                    owner_user_id=other.user_id,
                    plan_id="saas-permanent-standard",
                ),
            ]
        )
        db.get(User, owner.user_id).market_user_id = 901
        session = db.get(UserSession, owner.session_row_id)
        session.market_user_id, session.market_access_token = 901, "owner-token"
    called = []

    async def upstream(token, market_owner_id):
        called.append((token, market_owner_id))
        with owner.factory.begin() as db:
            if change == "owner_transfer":
                db.get(Tenant, 88).owner_user_id = successor.user_id
            elif change == "member_moves":
                db.get(User, member.user_id).tenant_id = 89
            elif change == "market_rebind":
                db.get(User, owner.user_id).market_user_id = 902
                db.get(UserSession, owner.session_row_id).market_user_id = 902
            else:
                db.delete(db.get(UserSession, owner.session_row_id))
        return 3

    monkeypatch.setattr(market_account, "fetch_market_subscription_level", upstream)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.get("/api/workspace/intelligence", headers=member.headers)
    assert called == [("owner-token", 901)]
    assert response.status_code == 409
    assert "subscription_level" not in response.json()


@pytest.mark.parametrize(
    "invalid",
    [
        {"authorization_status": "legacy", "tier": "l6"},
        {"contract_version": "unapproved"},
        {"owner_user_id": 99},
        {"source_order_id": None},
        {"subscription_level": True},
        {"valid_from": "2999-01-01T00:00:00+00:00"},
        {"valid_until": "2000-01-01T00:00:00+00:00"},
        {"valid_until": None},
        {"valid_until": "2999-01-01T00:00:00"},
    ],
)
async def test_membership_evidence_cannot_be_replaced_by_tier_or_unbound_dates(invalid):
    import logging
    from unittest.mock import AsyncMock

    from app.fastapi_routes.market_bridge.membership import Membership

    contract = {
        "subscription_level": 6,
        "contract_version": "xcagi.membership.v1",
        "authorization_status": "active",
        "owner_user_id": 901,
        "source_order_id": "original-order",
        "valid_from": "2000-01-01T00:00:00+00:00",
        "valid_until": "2999-01-01T00:00:00+00:00",
    }
    contract.update(invalid)
    membership = Membership(
        AsyncMock(return_value={"membership": contract}), logging.getLogger(__name__)
    )
    assert await membership.subscription_level("owner-token", 901) is None


def test_unbound_cron_blocks_before_executor_but_manual_contract_survives(
    trusted_actor, monkeypatch
):
    from datetime import UTC, datetime

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.employee_runtime.scheduler_execution import _execute_job_task
    from app.application.tenant_workspace_prefs import (
        ENTERPRISE_LEVEL_KEY,
        enforce_autonomy_for_actor,
        patch_workspace_prefs,
    )
    from app.db.models.tenant import Tenant

    owner = trusted_actor(tenant_id=93, permissions=["employee.execute"])
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    repository = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=owner.factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: repository,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_execution_repository.get_task_execution_repository",
        lambda: queue,
    )
    with owner.factory.begin() as db:
        db.add(
            Tenant(
                id=93,
                code="autonomy-a",
                owner_user_id=owner.user_id,
                plan_id="saas-permanent-standard",
            )
        )
    patch_workspace_prefs("tenant:93", {ENTERPRISE_LEVEL_KEY: 6})
    execute = MagicMock(return_value={"success": True, "execution": {"outcome": "read_only"}})
    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execute
    )
    job = SimpleNamespace(
        job_id="original-job",
        employee_id="original-employee",
        task="read",
        next_run_at=datetime.now(UTC),
    )
    forged = {
        "trigger": "manual",
        "cron_job_id": "forged",
        "verified_autonomy_level": 6,
        "user_id": owner.user_id,
    }
    args = {
        "task": None,
        "input_data": forged,
        "user_id": 0,
        "workspace_root": None,
        "session_id": owner.session_id,
    }
    ok, denied, _ = _execute_job_task(job, source="cron", **args)
    assert not ok and denied["error_code"] == "scheduled_actor_unavailable"
    assert "life_actor_unavailable" in denied["error"]
    assert denied["execution"] == {"outcome": "not_executed", "committed": False}
    assert denied["retryable"] is False
    execute.assert_not_called()
    # A selected L6 and a forged payload still do not independently certify L4.
    with pytest.raises(ValueError, match="independent_certification_missing"):
        enforce_autonomy_for_actor(owner.user_id)
    args["user_id"] = owner.user_id
    ok, admitted, _ = _execute_job_task(job, source="manual", runtime_context=owner.context, **args)
    assert not ok and admitted["run_id"], admitted
    stored = repository.get(admitted["run_id"])
    assert stored.user_id == str(owner.user_id)
    assert stored.status != "completed" and not stored.tool_calls
    assert stored.metadata["cron_occurrence"]["job_id"] == job.job_id
    assert not {"trigger", "cron_job_id", "user_id"} & stored.steps[0].params["input"].keys()
    execute.assert_not_called()


def test_legacy_unbound_company_keeps_preferences_without_inventing_life(trusted_actor):
    from app.application.tenant_workspace_prefs import patch_workspace_prefs
    from app.db.models.tenant import Tenant

    legacy = trusted_actor(tenant_id=95)
    with legacy.factory.begin() as db:
        db.add(Tenant(id=95, code="unbound-legacy", owner_user_id=None))
    patch_workspace_prefs("tenant:95", {"product_flow_completed": True})
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.get("/api/workspace/prefs", headers=legacy.headers)
        assert response.status_code == 200
        assert response.json()["data"]["product_flow_completed"] is True
        assert response.json()["life_identity"] is None
        assert response.json()["life_identity_status"] == "unverified"


@pytest.mark.parametrize(
    "plan_id,session_status", [("saas-trial-30", 401), ("saas-personal-free", 200)]
)
def test_unentitled_software_preserves_identity_without_new_autonomy(
    trusted_actor, plan_id, session_status
):
    from datetime import timedelta

    from app.application.tenant_workspace_prefs import (
        ENTERPRISE_LEVEL_KEY,
        enforce_autonomy_for_actor,
        enterprise_autonomy_facts,
        get_workspace_prefs,
        patch_workspace_prefs,
        workspace_life_identity,
    )
    from app.db.models.tenant import Tenant
    from app.utils.time import utc_now_naive

    owner = trusted_actor(tenant_id=94)
    with owner.factory.begin() as db:
        db.add(
            Tenant(
                id=94,
                code="expired-life",
                owner_user_id=owner.user_id,
                plan_id=plan_id,
                trial_expires_at=utc_now_naive() - timedelta(days=1),
            )
        )
    patch_workspace_prefs("tenant:94", {ENTERPRISE_LEVEL_KEY: 6})
    original = workspace_life_identity(owner.user_id)
    prefs = get_workspace_prefs("tenant:94", strict=True)
    facts = enterprise_autonomy_facts(owner.user_id, prefs)
    assert facts["entitled_autonomy_level"] == 1
    assert facts["execution_autonomy_level"] == 6  # Saved choice is not an active grant.
    assert facts["autonomy_block_reason"] == "enterprise_license_inactive"
    with pytest.raises(ValueError, match="enterprise_license_inactive"):
        enforce_autonomy_for_actor(owner.user_id)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.get("/api/workspace/intelligence", headers=owner.headers)
        # The original auth contract rejects expired trial sessions. It is not
        # bypassed to read preferences, and it does not delete the life identity.
        assert response.status_code == session_status
        denied = client.put(
            "/api/workspace/intelligence",
            headers=owner.headers,
            json={
                "level": 6,
                "expected_owner_id": "tenant:94",
                "expected_revision": prefs["_revision"],
            },
        )
        assert denied.status_code == (401 if session_status == 401 else 403)
    assert workspace_life_identity(owner.user_id) == original
    assert get_workspace_prefs("tenant:94", strict=True) == prefs


@pytest.mark.parametrize("industry_id", ["业" * 33, "x" * 128])
def test_oversized_industry_is_rejected_before_any_write(monkeypatch, industry_id):
    app = FastAPI()
    app.include_router(router)
    user = SimpleNamespace(id=7)
    monkeypatch.setattr(
        "app.fastapi_routes.workspace_prefs_routes.get_logged_in_user",
        lambda _request: user,
    )
    writes = MagicMock()
    monkeypatch.setattr("app.fastapi_routes.workspace_prefs_routes.patch_workspace_prefs", writes)
    with TestClient(app) as client:
        response = client.patch("/api/workspace/prefs", json={"selected_industry_id": industry_id})
    assert response.status_code == 422
    writes.assert_not_called()


def test_industry_name_at_database_limit_is_not_truncated():
    industry_id = "业" * 32
    assert WorkspacePrefsPatch(selected_industry_id=industry_id).selected_industry_id == industry_id


@pytest.mark.asyncio
async def test_patch_workspace_prefs_keeps_success_when_market_sync_fails(monkeypatch):
    user = SimpleNamespace(id=7)

    monkeypatch.setattr(
        "app.fastapi_routes.workspace_prefs_routes.get_logged_in_user",
        lambda _request: user,
    )
    monkeypatch.setattr(
        "app.fastapi_routes.workspace_prefs_routes.resolve_workspace_owner_id",
        lambda _request, _user: "tenant:42",
    )
    monkeypatch.setattr(
        "app.fastapi_routes.workspace_prefs_routes.session_id_from_request",
        lambda _request: "sid-42",
    )
    monkeypatch.setattr(
        "app.fastapi_routes.workspace_prefs_routes.patch_workspace_prefs",
        lambda _owner_id, partial: dict(partial),
    )
    monkeypatch.setattr(
        "app.fastapi_routes.workspace_prefs_routes.bind_selected_industry_for_user",
        lambda _user, industry_id, *, industry_mod_id="", owner_id=None: {
            "selected_industry_id": industry_id,
            "industry_mod_id": industry_mod_id,
            "owner_id": owner_id,
        },
    )

    async def fail_market_sync(_session_id: str, _industry_id: str):
        return {"success": False, "message": "market failed"}

    monkeypatch.setattr(
        "app.fastapi_routes.market_account.grant_market_enterprise_entitlements_for_session",
        fail_market_sync,
    )

    result = await patch_workspace_prefs_endpoint(
        WorkspacePrefsPatch(
            selected_industry_id="涂料",
            industry_mod_id="coating-industry",
        ),
        MagicMock(),
    )

    assert result["success"] is True
    assert result["owner_id"] == "tenant:42"
    assert result["data"]["selected_industry_id"] == "涂料"
    assert result["market_entitlements"]["success"] is False


@pytest.mark.asyncio
async def test_locked_prefs_write_does_not_block_upload_commit(monkeypatch, tmp_path):
    import asyncio
    import sqlite3
    import threading

    from app.fastapi_routes import workspace_prefs_routes as routes

    database = tmp_path / "concurrent.db"
    upload = sqlite3.connect(database)
    upload.execute("CREATE TABLE writes (kind TEXT)")
    upload.execute("INSERT INTO writes VALUES ('upload')")  # Hold the upload transaction open.
    entered = threading.Event()
    loop_thread = threading.get_ident()
    monkeypatch.setattr(routes, "get_logged_in_user", lambda _request: SimpleNamespace(id=7))
    monkeypatch.setattr(routes, "resolve_workspace_owner_id", lambda *_args: "tenant:42")
    monkeypatch.setattr(routes, "session_id_from_request", lambda _request: "sid-42")

    def write_prefs(owner_id, partial):
        assert threading.get_ident() != loop_thread
        assert owner_id == "tenant:42"
        with sqlite3.connect(database, timeout=10) as db:
            entered.set()
            db.execute("INSERT INTO writes VALUES ('prefs')")
        return partial

    monkeypatch.setattr(routes, "patch_workspace_prefs", write_prefs)
    pending = asyncio.create_task(
        patch_workspace_prefs_endpoint(
            WorkspacePrefsPatch(product_flow_completed=True), MagicMock()
        )
    )
    try:
        async with asyncio.timeout(5):
            while not entered.is_set():
                if pending.done():
                    await pending
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.02)
            assert not pending.done()  # The DB write waits, but this event loop still advances.
            upload.commit()
            result = await pending
        assert result["success"] is True
        assert upload.execute("SELECT kind FROM writes ORDER BY rowid").fetchall() == [
            ("upload",),
            ("prefs",),
        ]
    finally:
        upload.rollback()
        upload.close()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_concurrent_prefs_patches_preserve_local_merge_order(monkeypatch):
    import asyncio
    import time

    from app.fastapi_routes import workspace_prefs_routes as routes

    saved = {}
    active = []
    concurrency = []
    monkeypatch.setattr(routes, "get_logged_in_user", lambda _request: SimpleNamespace(id=7))
    monkeypatch.setattr(routes, "resolve_workspace_owner_id", lambda *_args: "tenant:42")
    monkeypatch.setattr(routes, "session_id_from_request", lambda _request: "sid-42")

    def read_merge_write(_owner, partial):
        active.append(True)
        concurrency.append(len(active))
        snapshot = dict(saved)
        time.sleep(0.05)
        snapshot.update(partial)
        saved.clear()
        saved.update(snapshot)
        active.pop()
        return snapshot

    monkeypatch.setattr(routes, "patch_workspace_prefs", read_merge_write)
    results = await asyncio.gather(
        patch_workspace_prefs_endpoint(
            WorkspacePrefsPatch(product_flow_completed=True), MagicMock()
        ),
        patch_workspace_prefs_endpoint(
            WorkspacePrefsPatch(host_pack_acknowledged=True), MagicMock()
        ),
    )
    assert all(result["success"] for result in results)
    assert max(concurrency) == 1
    assert saved == {"product_flow_completed": True, "host_pack_acknowledged": True}


@pytest.mark.asyncio
async def test_cancelled_request_keeps_write_serial_until_worker_finishes(monkeypatch):
    import asyncio
    import threading

    from app.fastapi_routes import workspace_prefs_routes as routes

    started, release, second_started = threading.Event(), threading.Event(), threading.Event()
    calls = []
    monkeypatch.setattr(routes, "get_logged_in_user", lambda _request: SimpleNamespace(id=7))
    monkeypatch.setattr(routes, "resolve_workspace_owner_id", lambda *_args: "tenant:42")
    monkeypatch.setattr(routes, "session_id_from_request", lambda _request: "sid-42")

    def write(_owner, partial):
        calls.append(partial)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        else:
            second_started.set()
        return partial

    monkeypatch.setattr(routes, "patch_workspace_prefs", write)
    first = asyncio.create_task(
        patch_workspace_prefs_endpoint(
            WorkspacePrefsPatch(product_flow_completed=True), MagicMock()
        )
    )
    pending = [first]
    try:
        async with asyncio.timeout(5):
            while not started.is_set():
                await asyncio.sleep(0.005)
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            second = asyncio.create_task(
                patch_workspace_prefs_endpoint(
                    WorkspacePrefsPatch(host_pack_acknowledged=True), MagicMock()
                )
            )
            cancelled_waiter = asyncio.create_task(
                patch_workspace_prefs_endpoint(WorkspacePrefsPatch(), MagicMock())
            )
            pending.extend([second, cancelled_waiter])
            await asyncio.sleep(0.03)
            cancelled_waiter.cancel()
            await asyncio.gather(cancelled_waiter, return_exceptions=True)
            assert not second_started.is_set()
            release.set()
            assert (await second)["success"] is True
            assert len(calls) == 2  # A cancelled queued request must never start its write.
    finally:
        release.set()
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.gather(*tuple(routes._PREFS_JOBS), return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_at_idle_limiter_checkpoint_does_not_leak_token(monkeypatch):
    import asyncio

    from app.fastapi_routes import workspace_prefs_routes as routes

    monkeypatch.setattr(
        routes, "_patch_local_prefs", lambda *_args: ({}, "tenant:42", "", "sid-42")
    )
    first = asyncio.create_task(patch_workspace_prefs_endpoint(WorkspacePrefsPatch(), MagicMock()))
    await asyncio.sleep(0)  # Cancel at acquire's fast-path checkpoint, before a worker starts.
    first.cancel()
    outcome = (await asyncio.gather(first, return_exceptions=True))[0]
    assert isinstance(outcome, asyncio.CancelledError)
    async with asyncio.timeout(5):
        result = await patch_workspace_prefs_endpoint(WorkspacePrefsPatch(), MagicMock())
    assert result["success"] is True


def test_workspace_revision_is_shared_across_clients_and_stale_patch_gets_409(monkeypatch):
    from app.fastapi_routes import workspace_prefs_routes as routes

    user = SimpleNamespace(id=7, tenant_id=42)
    monkeypatch.setattr(routes, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(routes, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(routes, "resolve_workspace_owner_id", lambda _request, _user: "tenant:42")
    monkeypatch.setattr(routes, "session_id_from_request", lambda _request: "sid-42")
    monkeypatch.setattr(routes, "workspace_life_identity", lambda _actor_id: {"life_id": "test"})

    rows = {}

    class PreferenceStore:
        def get_preference(self, owner, key):
            return rows.get((owner, key))

        def mutate_preference(self, owner, key, transform):
            value = transform(rows.get((owner, key)))
            rows[(owner, key)] = value
            return value

    monkeypatch.setattr(
        "app.domain.shared_services.user_preference_service.get_user_preference_service",
        lambda: PreferenceStore(),
    )
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as desktop, TestClient(app) as mobile:
        start_desktop = desktop.get("/api/workspace/prefs").json()
        start_mobile = mobile.get("/api/workspace/prefs").json()
        assert start_desktop["revision"] == start_mobile["revision"] == 0

        first = desktop.patch(
            "/api/workspace/prefs",
            json={"host_pack_acknowledged": True, "expected_revision": 0},
        )
        assert first.status_code == 200
        assert first.json()["revision"] == 1
        assert first.json()["data"]["_revision"] == 1

        stale = mobile.patch(
            "/api/workspace/prefs",
            json={"host_pack_acknowledged": False, "expected_revision": 0},
        )
        assert stale.status_code == 409
        assert stale.json()["detail"]["error_code"] == "workspace_prefs_version_conflict"
        assert desktop.get("/api/workspace/prefs").json()["revision"] == 1

        newer = mobile.get("/api/workspace/prefs").json()
        assert newer["data"]["host_pack_acknowledged"] is True
        second = mobile.patch(
            "/api/workspace/prefs",
            json={"product_flow_completed": True, "expected_revision": newer["revision"]},
        )
        assert second.status_code == 200
        assert second.json()["revision"] == 2
        assert desktop.get("/api/workspace/prefs").json()["data"]["product_flow_completed"] is True

        invalid = mobile.patch(
            "/api/workspace/prefs",
            json={"product_flow_completed": False, "expected_revision": True},
        )
        assert invalid.status_code == 422


def test_workspace_stale_industry_update_rejected_before_binding(monkeypatch):
    from app.application.tenant_workspace_prefs import WorkspacePrefsVersionConflict
    from app.fastapi_routes import workspace_prefs_routes as routes

    user = SimpleNamespace(id=7)
    bind = MagicMock()
    monkeypatch.setattr(routes, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(routes, "resolve_workspace_owner_id", lambda *_: "tenant:42")
    monkeypatch.setattr(routes, "bind_selected_industry_for_user", bind)

    def conflict(_owner, _partial, *, expected_revision):
        assert expected_revision == 0
        raise WorkspacePrefsVersionConflict("workspace_prefs_version_conflict")

    monkeypatch.setattr(routes, "patch_workspace_prefs", conflict)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        denied = client.patch(
            "/api/workspace/prefs",
            json={"selected_industry_id": "涂料", "expected_revision": 0},
        )
    assert denied.status_code == 409
    bind.assert_not_called()


@pytest.mark.asyncio
async def test_versioned_industry_patch_keeps_single_preference_revision(monkeypatch):
    from app.fastapi_routes import workspace_prefs_routes as routes

    user = SimpleNamespace(id=7)
    observed = []
    monkeypatch.setattr(routes, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(routes, "resolve_workspace_owner_id", lambda *_: "tenant:42")
    monkeypatch.setattr(routes, "session_id_from_request", lambda _request: "sid-42")

    def write(owner, partial, *, expected_revision):
        observed.append(("prefs", owner, expected_revision))
        return {"selected_industry_id": partial["selected_industry_id"], "_revision": 5}

    def bind(actor, industry_id, *, persist_workspace_prefs, **kwargs):
        observed.append(("user", industry_id, persist_workspace_prefs))
        assert actor is user
        return {"_revision": 6}  # Must not be used as the response version.

    async def sync(*_args):
        return {"success": True}

    monkeypatch.setattr(routes, "patch_workspace_prefs", write)
    monkeypatch.setattr(routes, "bind_selected_industry_for_user", bind)
    monkeypatch.setattr(routes, "_try_grant_market_entitlements", sync)
    result = await routes.patch_workspace_prefs_endpoint(
        WorkspacePrefsPatch(selected_industry_id="涂料", expected_revision=4),
        MagicMock(),
    )
    assert result["success"] is True
    assert result["revision"] == 5
    assert observed == [("prefs", "tenant:42", 4), ("user", "涂料", False)]


def test_workspace_expected_owner_rejects_account_switch_before_any_write(monkeypatch):
    from app.fastapi_routes import workspace_prefs_routes as routes

    user = SimpleNamespace(id=8)
    write = MagicMock()
    monkeypatch.setattr(routes, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(routes, "resolve_workspace_owner_id", lambda *_: "tenant:99")
    monkeypatch.setattr(routes, "patch_workspace_prefs", write)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        result = client.patch(
            "/api/workspace/prefs",
            json={
                "expected_revision": 1,
                "expected_owner_id": "tenant:42",
                "host_pack_acknowledged": True,
            },
        )
    assert result.status_code == 409
    assert result.json()["detail"]["error_code"] == "workspace_prefs_owner_changed"
    write.assert_not_called()
