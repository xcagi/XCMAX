"""Explicit test-owned database and bounded upstream throttling handling."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError

import pytest


def provision_native_checkpoint_schema(engine):
    """Run the real offline migration before a test reopens guarded task storage."""
    from pathlib import Path

    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    migration = ScriptDirectory.from_config(config).get_revision("2026_11_19_native_checkpoints")
    assert migration is not None
    with engine.connect() as db, Operations.context(MigrationContext.configure(db)):
        migration.module.upgrade()


@pytest.fixture
def isolated_login_host_db(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app import db as host_db
    from app.db.db_base import Base

    engine = create_engine(f"sqlite:///{tmp_path / 'login.sqlite'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(host_db, "HostSessionLocal", sessionmaker(bind=engine))
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def trusted_actor(tmp_path, monkeypatch):
    """Opt-in real host sessions, role grants and Principal binding for tool tests."""
    import json
    import uuid
    from datetime import timedelta
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool
    from starlette.requests import Request

    from app import db as host_db
    from app.db.db_base import Base
    from app.db.models.permission import DEFAULT_ROLES, Permission, Role
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.domain.shared_services.session_service import SessionService
    from app.fastapi_routes.domains.agent.route_support import authenticated_runtime_context
    from app.infrastructure.auth import agent_principal, dependencies
    from app.infrastructure.auth.agent_principal import require_agent_principal
    from app.utils.time import utc_now_naive

    # Lazy imports during another test's resolver patch must not retain its fake actor.
    # This fixture exercises the real resolver against its real session rows.
    monkeypatch.setattr(agent_principal, "resolve_session_user", dependencies.resolve_session_user)
    # NullPool closes each checkout on session return, so dispose cannot leave
    # QueuePool leftovers to be collected as unclosed sqlite connections.
    engine = create_engine(
        f"sqlite:///{tmp_path / 'trusted-actors.sqlite'}",
        poolclass=NullPool,
        connect_args={"check_same_thread": False},
    )
    monkeypatch.setenv("DATABASE_URL", str(engine.url))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(host_db, "HostSessionLocal", factory)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_session_service", SessionService
    )

    def create(
        *, user_id=None, tenant_id=7, role="user", tier="enterprise", mod_id="", permissions=None
    ):
        session_id = uuid.uuid4().hex
        codes = (
            permissions
            if permissions is not None
            else next((r["permissions"] for r in DEFAULT_ROLES if r["name"] == role), [])
        )
        with factory.begin() as db:
            role_row = db.query(Role).filter_by(name=role).first()
            if role_row is None:
                role_row = Role(name=role)
                db.add(role_row)
                for code in codes:
                    permission = db.query(Permission).filter_by(code=code).first()
                    if permission is None:
                        permission = Permission(code=code, name=code)
                        db.add(permission)
                    role_row.permissions.append(permission)
            user = db.get(User, user_id) if user_id is not None else None
            if user is None:
                user = User(
                    username=f"actor-{session_id}",
                    password="unused",
                    tenant_id=tenant_id,
                    role=role,
                    tier=tier,
                )
                if user_id is not None:
                    user.id = user_id
                db.add(user)
                db.flush()
            user_id_value = user.id
            row = UserSession(
                session_id=session_id,
                user_id=user_id_value,
                expires_at=utc_now_naive() + timedelta(hours=1),
                entitled_mod_ids_json=json.dumps([mod_id] if mod_id else []),
            )
            db.add(row)
            db.flush()
            session_row_id = row.id
        headers = {"X-Session-ID": session_id}
        if mod_id:
            headers["X-XCAGI-Active-Mod-Id"] = mod_id
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/tools/execute",
                "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            }
        )
        principal = require_agent_principal(request, x_user_id=None)
        return SimpleNamespace(
            principal=principal,
            context=authenticated_runtime_context({}, principal),
            headers=headers,
            request=request,
            factory=factory,
            user_id=user_id_value,
            tenant_id=tenant_id,
            session_id=session_id,
            session_row_id=session_row_id,
        )

    try:
        yield create
    finally:
        from app.infrastructure.experience_readback import drain_experience_readback

        # Optional readback daemons may still hold this engine after a timeout.
        drain_experience_readback()
        engine.dispose()


@pytest.fixture
def conversation_storage(tmp_path, monkeypatch):
    """Use the production transaction scope with a test-owned conversation database."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import session as db_session
    from app.db.models import AIConversation, AIConversationSession, User
    from app.domain.shared_services import conversation_service

    engine = create_engine(f"sqlite:///{tmp_path / 'conversations.sqlite'}")
    for model in (User, AIConversationSession, AIConversation):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.add_all(
            User(id=owner, username=f"conversation-owner-{owner}", password="unused")
            for owner in (1, 7, 123)
        )
    monkeypatch.setattr(db_session, "SessionLocal", factory)
    monkeypatch.setattr(conversation_service, "notify_user", lambda **kwargs: None)
    try:
        yield factory
    finally:
        engine.dispose()


def retry_throttled_fetch(fetch, *, sleep=time.sleep):
    """Retry 429/503, honor Retry-After, and still fail when retries exhaust."""

    def wrapped(path):
        for attempt in range(3):
            try:
                return fetch(path)
            except HTTPError as exc:
                if exc.code not in (429, 503) or attempt == 2:
                    raise
                raw = exc.headers.get("Retry-After", "") if exc.headers else ""
                try:
                    delay = float(raw)
                except ValueError:
                    try:
                        delay = (parsedate_to_datetime(raw) - datetime.now(UTC)).total_seconds()
                    except (TypeError, ValueError):
                        delay = 15 * (attempt + 1)
                if delay > 120:
                    raise
                sleep(max(0, delay))
        raise AssertionError("Unreachable retry state")

    return wrapped


@pytest.fixture
def dialogue_db(monkeypatch, tmp_path_factory):
    from contextlib import contextmanager

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.ai_chat import dialogue_memory
    from app.db.models import AIConversation, AIConversationSession, User

    database_url = f"sqlite:///{tmp_path_factory.mktemp('dialogue-sql') / 'history.sqlite'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    engine = create_engine(database_url, connect_args={"timeout": 10})
    for table in (User.__table__, AIConversationSession.__table__, AIConversation.__table__):
        table.create(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        db.add_all(
            User(id=i, username=f"owner-{i}", password="test") for i in (1, 2, 31, 41, 42, 71)
        )
        db.commit()

    @contextmanager
    def isolated_db():
        with factory() as db:
            yield db

    monkeypatch.setattr("app.application.task_conversation_store.get_db", isolated_db)
    yield factory
    for lease in tuple(dialogue_memory._INFLIGHT.values()):
        lease.release()
    dialogue_memory._INFLIGHT.clear()
    engine.dispose()


@pytest.fixture
def official_customer_readback(trusted_actor, monkeypatch):
    from app.application.tools.workflow_tools.dispatch import execute_registered_workflow_tool
    from app.db.models.purchase_unit import PurchaseUnit
    from app.infrastructure.tenant_scope import tenant_scope
    from app.utils.json_safe import json_safe

    actor = trusted_actor(role="admin", permissions=["customer.view"])
    monkeypatch.setattr("app.application.customer_app_service.get_customers_session", actor.factory)
    PurchaseUnit.__table__.create(actor.factory.kw["bind"], checkfirst=True)
    with actor.factory.begin() as db:
        db.add(PurchaseUnit(unit_name="resolved", tenant_id=actor.tenant_id, is_active=True))

    official_schema = {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "data": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {"customer_name": {"type": "string"}},
                    "required": ["customer_name"],
                },
            },
            "total": {"type": "integer"},
            "raw": {"type": "object"},
        },
        "required": ["success", "data"],
    }
    with tenant_scope(actor.tenant_id):
        official = json_safe(
            execute_registered_workflow_tool(
                "customers", "query", {"keyword": "resolved", "_runtime_context": actor.context}
            )
        )
    assert official["success"] is True
    assert official["data"][0]["customer_name"] == "resolved"
    return actor, official_schema, official


def bind_official_customer_readback(current, source, actor, official, *, verified):
    import copy

    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.run_models import ToolCall
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    source.params = {"keyword": "resolved"}
    source.status, source.output = "completed", official
    call = ToolCall(
        source.step_id,
        source.node_id,
        source.tool_id,
        source.action,
        params=copy.deepcopy(source.params),
        output=copy.deepcopy(source.output),
        status="completed",
    )
    context = {
        **actor.context,
        **current.metadata["runtime_context"],
        **task_execution_context(current, source),
        "user_id": current.user_id,
        "tenant_id": str(actor.tenant_id),
        "run_id": current.run_id,
        "step_id": source.step_id,
        "node_id": source.node_id,
    }
    freeze_verification_contract(
        current, source, call, get_tool_action_spec(source.tool_id, source.action), context
    )
    bind_execution_receipt(call)
    if verified:
        assert verify_step_result(run=current, step=source, call=call, context=context)["accepted"]
    current.tool_calls.append(call)
