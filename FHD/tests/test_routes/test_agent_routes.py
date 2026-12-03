from __future__ import annotations

import copy
import json
import sqlite3
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator import (
    AgentOrchestrator,
    InMemoryAgentRunRepository,
    get_agent_run_repository,
    set_agent_run_repository_for_tests,
)
from app.application.agent_orchestrator.run_control import clear_run_controls_for_tests
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.task_dispatcher import (
    set_agent_task_dispatcher_for_tests,
    stop_agent_task_dispatcher,
)
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
    get_task_execution_repository,
    set_task_execution_repository_for_tests,
)
from app.fastapi_routes.domains.agent.agent_routes import router
from app.infrastructure.auth.agent_principal import (
    AgentPrincipal,
    require_agent_principal,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_agent_principal_keeps_actor_but_uses_verified_tutorial_tenant(
    trusted_actor,
) -> None:
    actor = trusted_actor(user_id=17, tenant_id=7)
    request = actor.request
    request.state.tutorial_active = True
    request.state.tenant_id = 29
    principal = require_agent_principal(request)

    assert principal.user_id == "17"
    assert principal.tenant_id == "29"
    assert principal.actor_authorization["tenant_id"] == "7"
    assert principal.actor_authorization["execution_tenant_id"] == "29"


@pytest.fixture(autouse=True)
def _isolated_agent_task_repositories(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.approval_consumption_repository import (
        SQLAlchemyApprovalConsumptionRepository,
    )
    from app.db.models.agent_approval import AgentApprovalConsumption

    engine = create_engine(f"sqlite:///{tmp_path / 'approval-consumption.db'}")
    AgentApprovalConsumption.__table__.create(engine)
    repository = SQLAlchemyApprovalConsumptionRepository(sessionmaker(bind=engine))
    monkeypatch.setattr(
        "app.application.agent_orchestrator.approval_grant._consumption_repository",
        lambda: repository,
    )
    set_agent_run_repository_for_tests(InMemoryAgentRunRepository())
    set_task_execution_repository_for_tests(InMemoryTaskExecutionRepository())
    set_agent_task_dispatcher_for_tests(None)
    yield
    stop_agent_task_dispatcher(timeout=0)
    set_agent_task_dispatcher_for_tests(None)
    set_task_execution_repository_for_tests(None)
    set_agent_run_repository_for_tests(None)
    engine.dispose()


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/agent/tasks/private-task"),
        ("POST", "/api/agent/tasks/private-task/read"),
        ("POST", "/api/agent/tasks/private-task/archive"),
    ],
)
def test_empty_tenant_cannot_access_scoped_task(method, path):
    from app.application.agent_orchestrator.task_models import AgentTask

    repo = get_agent_run_repository()
    task = AgentTask(
        task_id="private-task",
        user_id="u1",
        tenant_id="other",
        title="private tenant result",
        status="completed",
        attention_state="result_unread",
    )
    repo.save_task(task)
    before = repo.get_task(user_id="u1", task_id=task.task_id, tenant_id="other").to_dict()
    response = _client().request(method, path)
    assert response.status_code == 404
    assert "private tenant result" not in response.text
    assert repo.get_task(user_id="u1", task_id=task.task_id, tenant_id="other").to_dict() == before


@pytest.mark.parametrize("path", ["/api/agent/tasks", "/api/agent/tasks/events/stream?once=true"])
def test_empty_tenant_task_feeds_exclude_scoped_tasks(path):
    from app.application.agent_orchestrator.task_models import AgentTask

    repo = get_agent_run_repository()
    repo.save_task(
        AgentTask(
            task_id="private-task",
            user_id="u1",
            tenant_id="other",
            title="private tenant result",
        )
    )
    repo.save_task(AgentTask(task_id="public-task", user_id="u1", title="own unscoped task"))
    response = _client().get(path)
    assert response.status_code == 200
    assert "private tenant result" not in response.text
    assert "own unscoped task" in response.text


def test_empty_tenant_does_not_deduplicate_another_tenants_task():
    body = {
        "task_id": "same-id",
        "title": "查询产品",
        "tool_id": "products",
        "action": "query",
        "params": {"keyword": "5003"},
    }
    scoped = _client(tenant_id="other").post("/api/agent/tasks", json=body)
    unscoped = _client().post("/api/agent/tasks", json=body)
    assert scoped.status_code == unscoped.status_code == 202
    assert unscoped.json()["deduplicated"] is False
    assert scoped.json()["data"]["run_id"] != unscoped.json()["data"]["run_id"]
    repeated = _client().post("/api/agent/tasks", json=body)
    assert repeated.json()["deduplicated"] is True
    assert repeated.json()["data"]["run_id"] == unscoped.json()["data"]["run_id"]


@pytest.mark.parametrize(
    "body, message",
    [
        (
            {"task_id": "bad-tool", "title": "x", "tool_id": "nope", "action": "run"},
            "未注册的工具动作",
        ),
        ({"task_id": "missing-tool", "title": "x"}, "任务参数无效: tool_id 不能为空"),
    ],
)
def test_create_task_reports_invalid_tool_reason(body, message):
    response = _client().post("/api/agent/tasks", json=body)
    assert response.status_code == 400
    assert message in response.json()["message"]


@pytest.mark.parametrize("second_mod", ["mod-b", ""])
def test_unified_task_deduplication_rejects_different_mod_scope(second_mod):
    body = {
        "task_id": "same-mod-task-id",
        "title": "查询产品",
        "tool_id": "products",
        "action": "query",
        "params": {"keyword": "5003"},
    }
    first_client = _client(
        mod_authorization={"mod_id": "mod-a", "session_row_id": 1, "user_id": "u1"}
    )
    first = first_client.post("/api/agent/tasks", json=body)
    assert first.status_code == 202
    run_id = first.json()["data"]["run_id"]
    before = get_agent_run_repository().get(run_id).to_dict()
    second = _client(mod_authorization={"mod_id": second_mod} if second_mod else None)
    rejected = second.post("/api/agent/tasks", json=body)
    assert rejected.status_code == 409
    assert run_id not in rejected.text
    assert get_agent_run_repository().get(run_id).to_dict() == before
    same = first_client.post("/api/agent/tasks", json=body)
    assert same.json()["deduplicated"] is True
    assert same.json()["data"]["run_id"] == run_id


@pytest.mark.parametrize(
    "method,suffix",
    [("GET", ""), ("GET", "/events"), ("POST", "/cancel"), ("POST", "/pause")],
)
@pytest.mark.parametrize("other_mod", ["mod-b", ""])
def test_run_access_rejects_cross_mod_scope(method, suffix, other_mod):
    owner = _client(mod_authorization={"mod_id": "mod-a", "session_row_id": 1, "user_id": "u1"})
    created = owner.post(
        "/api/agent/tasks",
        json={
            "task_id": "private-mod-task",
            "title": "查询产品",
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "5003"},
        },
    )
    assert created.status_code == 202
    run_id = created.json()["data"]["run_id"]
    before = get_agent_run_repository().get(run_id).to_dict()
    other = _client(mod_authorization={"mod_id": other_mod} if other_mod else None)
    rejected = other.request(method, f"/api/agent/runs/{run_id}{suffix}")
    assert rejected.status_code == 403
    assert run_id not in rejected.text
    assert get_agent_run_repository().get(run_id).to_dict() == before
    assert owner.get(f"/api/agent/runs/{run_id}").status_code == 200


@pytest.mark.parametrize("method,suffix", [("GET", ""), ("POST", "/read"), ("POST", "/archive")])
@pytest.mark.parametrize("other_mod", ["mod-b", ""])
def test_task_access_rejects_cross_mod_scope(method, suffix, other_mod):
    owner = _client(mod_authorization={"mod_id": "mod-a", "session_row_id": 1, "user_id": "u1"})
    created = owner.post(
        "/api/agent/tasks",
        json={
            "task_id": "private-mod-task",
            "title": "查询产品",
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "5003"},
        },
    )
    assert created.status_code == 202
    orchestrator = AgentOrchestrator()
    before = orchestrator.get_task(user_id="u1", task_id="private-mod-task", tenant_id="").to_dict()
    other = _client(mod_authorization={"mod_id": other_mod} if other_mod else None)
    response = other.request(method, f"/api/agent/tasks/private-mod-task{suffix}")
    assert response.status_code == 404
    assert "private-mod-task" not in response.text
    assert (
        orchestrator.get_task(user_id="u1", task_id="private-mod-task", tenant_id="").to_dict()
        == before
    )
    assert owner.get("/api/agent/tasks/private-mod-task").status_code == 200


def test_task_collection_filters_mod_before_limit_and_stream_snapshot():
    owner = _client(mod_authorization={"mod_id": "mod-a", "session_row_id": 1, "user_id": "u1"})
    other = _client(mod_authorization={"mod_id": "mod-b", "session_row_id": 2, "user_id": "u1"})
    body = {
        "title": "查询产品",
        "tool_id": "products",
        "action": "query",
        "params": {"keyword": "5003"},
    }
    assert (
        owner.post("/api/agent/tasks", json={**body, "task_id": "visible-task"}).status_code == 202
    )
    for index in range(101):
        assert (
            other.post(
                "/api/agent/tasks", json={**body, "task_id": f"hidden-task-{index}"}
            ).status_code
            == 202
        )
    listing = owner.get("/api/agent/tasks?limit=1").json()
    assert [task["task_id"] for task in listing["data"]] == ["visible-task"]
    assert listing["count"] == 1
    runs = owner.get("/api/agent/runs?limit=1").json()
    assert runs["count"] == 1
    assert runs["data"][0]["metadata"]["task_context"]["task_id"] == "visible-task"
    assert _client().get("/api/agent/runs").json()["data"] == []
    stream = owner.get("/api/agent/tasks/events/stream?once=true")
    assert stream.status_code == 200
    assert "visible-task" in stream.text
    assert "hidden-task" not in stream.text
    runtime = owner.get("/api/agent/task-runtime").json()
    assert runtime["data"]["progress"]["task_count"] == 1
    assert _client().get("/api/agent/tasks").json()["data"] == []


def test_runtime_active_count_excludes_other_accounts_and_mods():
    repository = get_agent_run_repository()
    active = []
    for user, mod, tenant in [
        ("u1", "a", ""),
        ("u1", "b", ""),
        ("u2", "a", ""),
        ("u1", "a", "other"),
    ]:
        run = AgentRun(user_id=user, message="active")
        run.metadata["runtime_context"] = {
            "tenant_id": tenant,
            "_mod_authorization": {"mod_id": mod},
        }
        repository.save(run)
        active.append({"run_id": run.run_id})
    dispatcher = MagicMock()
    dispatcher.snapshot.return_value = {
        "running": True,
        "max_workers": 4,
        "active_count": 4,
        "active": active,
    }
    with patch(
        "app.fastapi_routes.domains.agent.task_routes.get_agent_task_dispatcher",
        return_value=dispatcher,
    ):
        response = _client(mod_authorization={"mod_id": "a"}).get("/api/agent/task-runtime")
    assert response.status_code == 200
    assert response.json()["data"]["active_count"] == 1


def _drain_background_run(run_id: str) -> AgentRun:
    queue = get_task_execution_repository()
    claimed = queue.claim("route-test-worker", lease_seconds=30)
    assert claimed is not None and claimed.run_id == run_id
    run = AgentOrchestrator().execute_dispatched_run(
        run_id,
        recovered=claimed.recovery_count > 0,
    )
    assert run is not None
    from app.application.agent_orchestrator.task_execution_models import (
        dispatched_run_state,
    )

    state, error_code = dispatched_run_state(run)
    queue.finish(
        run_id,
        "route-test-worker",
        state,
        error_code=error_code,
        execution_count=claimed.execution_count,
    )
    return run


def _client(
    user_id: str | None = "u1",
    *,
    tenant_id: str = "",
    mod_authorization=None,
    is_admin=False,
    actor=None,
) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    if user_id is not None:
        from app.infrastructure.auth.agent_stream import require_stream_authorizer

        async def test_authorized():
            return True

        app.dependency_overrides[require_stream_authorizer] = lambda: test_authorized
        app.dependency_overrides[require_agent_principal] = lambda: (
            actor.principal
            if actor
            else AgentPrincipal(
                user_id=user_id,
                tenant_id=tenant_id,
                mod_authorization=mod_authorization,
                is_admin=is_admin,
            )
        )
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def delivery_route_boundary(monkeypatch):
    from app.application.ai_chat import queued_chat_delivery

    repository = get_agent_run_repository()
    run = repository.save(
        AgentRun(
            user_id="u1",
            message="private delivery boundary",
            metadata={
                "runtime_context": {"tenant_id": "7", "_mod_authorization": {"mod_id": "mod-a"}},
                "task_context": {"task_id": "delivery-route-task", "attempt": 2},
            },
        )
    )
    task = repository.get_task(user_id="u1", tenant_id="7", task_id="delivery-route-task")
    original_run, original_task = run.to_dict(), task.to_dict()
    # Positive session-authenticated SQL decisions are covered by
    # test_xiaox_chat_delivery; these boundaries must reject before that service.
    service = MagicMock(side_effect=AssertionError("delivery service must not be reached"))
    monkeypatch.setattr(queued_chat_delivery, "delivery_acceptance", service)
    monkeypatch.setattr(queued_chat_delivery, "decide_delivery", service)
    yield run, task
    service.assert_not_called()
    assert repository.get(run.run_id).to_dict() == original_run
    assert repository.get_task(user_id="u1", tenant_id="7", task_id=task.task_id).to_dict() == (
        original_task
    )


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("scope", ["anonymous", "user", "tenant", "mod"])
def test_delivery_route_rejects_anonymous_and_foreign_scope(delivery_route_boundary, method, scope):
    _run, task = delivery_route_boundary
    client = _client(
        user_id=None if scope == "anonymous" else "other" if scope == "user" else "u1",
        tenant_id="8" if scope == "tenant" else "7",
        mod_authorization={"mod_id": "mod-b" if scope == "mod" else "mod-a"},
    )
    response = client.request(
        method,
        f"/api/agent/tasks/{task.task_id}/delivery",
        **(
            {"json": {"decision": "accept", "request_id": "request", "manifest_sha256": "a" * 64}}
            if method == "POST"
            else {}
        ),
    )
    assert response.status_code == (401 if scope == "anonymous" else 404), response.text
    assert "private delivery boundary" not in response.text


@pytest.mark.parametrize(
    "invalid",
    [
        {"decision": "deliver"},
        {"request_id": ""},
        {"request_id": "r" * 161},
        {"manifest_sha256": "unverified"},
        {"notes": "n" * 4001},
        {"active_run_id": "different-run"},
    ],
)
def test_delivery_route_rejects_invalid_body_before_service(delivery_route_boundary, invalid):
    _run, task = delivery_route_boundary
    client = _client(tenant_id="7", mod_authorization={"mod_id": "mod-a"})
    response = client.post(
        f"/api/agent/tasks/{task.task_id}/delivery",
        json={
            "decision": "accept",
            "request_id": "request",
            "manifest_sha256": "a" * 64,
            **invalid,
        },
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("change", ["missing", "run", "task", "attempt"])
def test_delivery_route_rejects_stale_task_run_mapping(
    delivery_route_boundary, monkeypatch, method, change
):
    run, task = delivery_route_boundary
    stale = copy.deepcopy(run)
    if change == "run":
        stale.run_id = "historical-run"
    elif change == "task":
        stale.metadata["task_context"]["task_id"] = "another-task"
    elif change == "attempt":
        stale.metadata["task_context"]["attempt"] = 1
    monkeypatch.setattr(
        AgentOrchestrator, "get_run", lambda *_args: None if change == "missing" else stale
    )
    client = _client(tenant_id="7", mod_authorization={"mod_id": "mod-a"})
    response = client.request(
        method,
        f"/api/agent/tasks/{task.task_id}/delivery",
        **(
            {"json": {"decision": "accept", "request_id": "request", "manifest_sha256": "a" * 64}}
            if method == "POST"
            else {}
        ),
    )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "delivery_changed"


@pytest.mark.parametrize(("code", "status"), [("owner_changed", 403), ("delivery_changed", 409)])
def test_delivery_route_does_not_serialize_internal_exception(
    delivery_route_boundary, monkeypatch, code, status
):
    from app.application.ai_chat import queued_chat_delivery
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    def reject(*_args):
        raise XiaoxBindingError(code, "internal stack details at /private/test/task.py")

    monkeypatch.setattr(queued_chat_delivery, "delivery_acceptance", reject)
    _run, task = delivery_route_boundary
    client = _client(tenant_id="7", mod_authorization={"mod_id": "mod-a"})
    response = client.get(f"/api/agent/tasks/{task.task_id}/delivery")
    assert response.status_code == status
    assert response.json()["code"] == code
    assert "internal stack details" not in response.text


def test_original_call_receipts_share_authorized_run_readback():
    from app.application.agent_orchestrator.run_models import LLMCall

    repository = get_agent_run_repository()
    run = AgentRun(
        user_id="u1",
        message="read original pending calls",
        metadata={
            "runtime_context": {"tenant_id": "7", "_mod_authorization": {"mod_id": "mod-a"}},
            "xiaox_runtime": {
                "model_requests": {
                    "original-model-request": {"state": "unknown", "model": "m", "attempt": 1}
                }
            },
        },
    )
    run.llm_calls = [LLMCall(call_id="original-model-request", model="m", status="unknown")]
    run.tool_calls = [
        ToolCall("step", "node", "test", "write", output={"success": False, "outcome": "unknown"})
    ]
    repository.save(run)
    original = repository.get(run.run_id).to_dict()
    owner = _client(tenant_id="7", mod_authorization={"mod_id": "mod-a"})
    response = owner.get(f"/api/agent/runs/{run.run_id}")
    assert response.status_code == 200
    receipts = response.json()["data"]["call_receipts"]
    assert {row["kind"] for row in receipts} == {"model", "tool"}
    assert all(row["execution"]["status"] == "unknown" for row in receipts)
    assert len([row for row in receipts if row["request_id"] == "original-model-request"]) == 1
    for client in (
        _client(user_id="other", tenant_id="7", mod_authorization={"mod_id": "mod-a"}),
        _client(tenant_id="8", mod_authorization={"mod_id": "mod-a"}),
        _client(tenant_id="7", mod_authorization={"mod_id": "mod-b"}),
    ):
        denied = client.get(f"/api/agent/runs/{run.run_id}")
        assert denied.status_code == 403
        assert "original-model-request" not in denied.text
    assert repository.get(run.run_id).to_dict() == original


def test_retry_rejects_recovery_state_without_legacy_non_retryable_flag():
    repository = get_agent_run_repository()
    run = AgentRun(
        user_id="u1",
        message="uncertain external write",
        status="blocked",
        metadata={"recovery": {"state": "manual_reconciliation_required"}},
    )
    repository.save(run)
    before = repository.get(run.run_id).to_dict()
    response = _client().post(f"/api/agent/runs/{run.run_id}/retry")
    assert response.status_code == 409
    assert repository.get(run.run_id).to_dict() == before
    assert len(repository.list_recent()) == 1


def test_resume_explains_unreconciled_result_without_state_changes():
    repository = get_agent_run_repository()
    run = AgentRun(user_id="u1", message="uncertain write", status="paused")
    run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    repository.save(run)
    before = repository.get(run.run_id).to_dict()
    response = _client().post(f"/api/agent/runs/{run.run_id}/resume", json={})
    assert response.status_code == 409
    assert "核对" in response.json()["message"]
    assert repository.get(run.run_id).to_dict() == before
    assert repository.latest_task_control(run.run_id) is None


def _seed_legacy_run(*, user_id="u1", runtime_context=None, write=False, enqueue=True):
    """Restore the already-frozen graph used by pre-Xiaox task control tests."""
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.fastapi_routes.domains.agent.route_support import enqueue_run

    node = (
        WorkflowNode(
            node_id="generate_shipment",
            tool_id="shipment_orders",
            action="generate",
            params={
                "unit_name": "星光贸易",
                "products": [{"model_number": "XG-5003", "quantity": 1}],
            },
        )
        if write
        else WorkflowNode(
            node_id="read_products",
            tool_id="business_db",
            action="read",
            params={"entity": "products", "keyword": "XG-5003"},
        )
    )
    orchestrator = AgentOrchestrator()
    run = orchestrator.start_run_from_plan(
        user_id=user_id,
        message="请为星光贸易生成发货单" if write else "查数据库产品 XG-5003",
        runtime_context=runtime_context,
        plan=PlanGraph(
            plan_id=f"legacy_{uuid.uuid4().hex}",
            intent="shipment_generate" if write else "business_db_read",
            nodes=[node],
        ),
        auto_execute=False,
    )
    if enqueue:
        run = orchestrator.stage_run_for_dispatch(run.run_id, requested_by=user_id)
        enqueue_run(run, requested_by=user_id)
    return run


@pytest.fixture
def route_read_source(tmp_path, monkeypatch):
    """Keep lifecycle fixtures backed by a separate tenant-scoped read connection."""
    from app.domain.shared_services.tools_workflow_erp import _registered_router_customers
    from app.domain.shared_services.tools_workflow_erp_master import _registered_router_products
    from app.infrastructure.tenant_scope import current_tenant_id, tenant_scope

    def prepare(actor, entity, rows, keyword):
        source = tmp_path / "original-read.sqlite3"
        with sqlite3.connect(source) as db:
            db.execute("CREATE TABLE records (tenant_id INTEGER, payload TEXT)")
            db.executemany(
                "INSERT INTO records VALUES (?, ?)",
                [(actor.tenant_id, json.dumps(row, ensure_ascii=False)) for row in rows]
                + [(actor.tenant_id + 1, json.dumps({"private": keyword}, ensure_ascii=False))],
            )
        queries = []

        def read(*, keyword, page, per_page, **_filters):
            tenant = current_tenant_id()
            assert tenant == actor.tenant_id
            queries.append((tenant, keyword, page, per_page))
            with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as db:
                data = [
                    json.loads(row[0])
                    for row in db.execute(
                        "SELECT payload FROM records WHERE tenant_id = ? AND payload LIKE ? "
                        "ORDER BY rowid LIMIT ? OFFSET ?",
                        (tenant, f"%{keyword}%", per_page, (page - 1) * per_page),
                    )
                ]
            return {"success": True, "data": data, "total": len(data)}

        service = SimpleNamespace(get_products=read, get_all=read)
        monkeypatch.setattr(
            "app.services.get_products_service"
            if entity == "products"
            else "app.application.get_customer_app_service",
            lambda: service,
        )
        router = (
            _registered_router_products if entity == "products" else _registered_router_customers
        )
        with tenant_scope(actor.tenant_id):
            output = router("query", {"keyword": keyword}, actor.context, "admin", "")
        assert output["data"] == rows
        queries.clear()
        return output, queries

    return prepare


def test_get_and_list_historical_agent_run(
    local_tools, trusted_actor, monkeypatch, route_read_source
) -> None:
    get_agent_run_repository().clear()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(user_id=17, role="admin")
    client = _client(actor=actor)
    source_output, source_reads = route_read_source(
        actor, "products", [{"model_number": "XG-5003"}], "XG-5003"
    )
    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        return_value=source_output,
    ) as mock_execute:
        queued = _seed_legacy_run(
            user_id=str(actor.user_id),
            runtime_context={**actor.context, "source": "route-test"},
        )
        assert queued.status == "queued"
        completed_run = _drain_background_run(queued.run_id)

    run = completed_run.to_dict()
    assert run["status"] == "completed"
    assert run["user_id"] == str(actor.user_id)
    assert run["intent"] == "business_db_read"
    assert run["metadata"]["runtime_context"]["source"] == "route-test"
    assert "run.completed" in [event["event_type"] for event in run["events"]]
    mock_execute.assert_called_once()
    assert mock_execute.call_args.args[:2] == ("business_db", "read")
    assert mock_execute.call_args.args[2]["_runtime_context"]["run_id"] == run["run_id"]
    assert run["tool_calls"][0]["output"]["data"] == [{"model_number": "XG-5003"}]
    assert run["tool_calls"][0]["metadata"]["verification"]["status"] == "verified"
    assert source_reads == [(actor.tenant_id, "XG-5003", 1, 20)]

    get_response = client.get(f"/api/agent/runs/{run['run_id']}")
    assert get_response.status_code == 200
    assert get_response.json()["data"]["run_id"] == run["run_id"]

    events_response = client.get(f"/api/agent/runs/{run['run_id']}/events")
    assert events_response.status_code == 200
    events_payload = events_response.json()
    assert events_payload["count"] == len(run["events"])
    assert events_payload["data"][-1]["event_type"] == "run.observed"
    assert events_payload["data"][-1]["data"]["status"] == "completed"
    assert sum(event["event_type"] == "run.completed" for event in events_payload["data"]) == 1
    assert [event["event_type"] for event in events_payload["data"][-3:]] == [
        "run.completed",
        "run.state_changed",
        "run.observed",
    ]
    completion, audit, _ = events_payload["data"][-3:]
    assert audit["data"]["from_status"] == "running"
    assert audit["data"]["to_status"] == "completed"
    assert audit["data"]["reason_event_id"] == completion["event_id"]
    assert audit["data"]["reason_code"] == "run.completed"
    assert audit["data"]["trace_id"] == run["trace_id"]
    observed = events_payload["data"][-1]["data"]
    assert observed["status"] == "completed" and observed["phase"] == "execution"
    assert observed["duration_scope"] == "active"
    assert observed["phase_duration_ms"] >= 0
    assert round(observed["phase_duration_ms"], 3) <= observed["duration_ms"]
    assert observed["duration_ms"] == run["metadata"]["active_duration_ms"]
    assert observed["trace_id"] == run["trace_id"]
    assert observed["run_id"] == run["run_id"]

    first_event_id = events_payload["data"][0]["event_id"]
    tail_response = client.get(
        f"/api/agent/runs/{run['run_id']}/events",
        params={"after_event_id": first_event_id},
    )
    assert tail_response.status_code == 200
    assert tail_response.json()["count"] == len(run["events"]) - 1

    stream_response = client.get(f"/api/agent/runs/{run['run_id']}/events/stream")
    assert stream_response.status_code == 200
    assert stream_response.headers["content-type"].startswith("text/event-stream")
    assert "event: run.completed" in stream_response.text
    assert "event: stream.closed" in stream_response.text
    assert (
        stream_response.text.index("event: run.completed\n")
        < stream_response.text.rindex("event: run.observed\n")
        < stream_response.text.index("event: stream.closed\n")
    )

    list_response = client.get("/api/agent/runs", params={"user_id": "u1"})
    assert list_response.status_code == 200
    list_payload = list_response.json()
    assert list_payload["count"] == 1
    assert list_payload["data"][0]["run_id"] == run["run_id"]


def test_record_observed_tool_run_is_owned_and_task_scoped() -> None:
    get_agent_run_repository().clear()
    response = _client("u1", tenant_id="shadow-tenant").post(
        "/api/agent/runs/observed-tool",
        json={
            "message": "查 5003 产品",
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "5003"},
            "output": {"success": True, "data": []},
            "response": "未找到",
            "runtime_context": {
                "task_id": "task-product-5003",
                "conversation_id": "conversation-product-5003",
            },
        },
    )
    assert response.status_code == 200
    reference = response.json()["data"]
    assert reference["status"] == "completed"
    assert reference["task_id"] == "task-product-5003"
    stored = get_agent_run_repository().get(reference["run_id"])
    assert stored is not None
    run = stored.to_dict()
    assert run["user_id"] == "u1"
    assert run["metadata"]["task_context"]["conversation_id"] == "conversation-product-5003"
    assert run["metadata"]["runtime_context"]["tenant_id"] == "shadow-tenant"
    assert run["tool_calls"][0]["tool_id"] == "products"
    assert run["metadata"]["runtime_context"]["observation_trust"] == ("authenticated_client")
    assert run["metadata"]["non_retryable"] is True


def test_record_observed_tool_rejects_write_or_unknown_tools() -> None:
    response = _client("u1").post(
        "/api/agent/runs/observed-tool",
        json={
            "message": "伪造写入",
            "tool_id": "business_db_write",
            "action": "create",
            "params": {},
            "output": {"success": True},
        },
    )
    assert response.status_code == 400


@pytest.mark.parametrize(
    "case",
    [
        "deep_unknown",
        "late_unknown",
        "nested_failure",
        "missing_success",
        "nonbool_success",
    ],
)
def test_observed_receipt_classification_survives_sql_storage_and_bounded_view(trusted_actor, case):
    from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    actor = trusted_actor(role="admin")
    set_agent_run_repository_for_tests(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    set_task_execution_repository_for_tests(
        SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    )
    output = {"success": True}
    if case == "deep_unknown":
        child = {"outcome_unknown": True}
        for _ in range(6):
            child = {"result": child}
        output["result"] = child
    elif case == "late_unknown":
        output.update({f"field_{index}": index for index in range(45)})
        output["requires_reconciliation"] = True
    elif case == "nested_failure":
        output["result"] = {"outputs": [{"success": False, "message": "child rejected"}]}
    elif case == "missing_success":
        output = {"message": "transport delivered"}
    else:
        output["success"] = "false"
    client = _client(actor=actor)
    with patch("app.application.facades.tools_facade.execute_registered_workflow_tool") as dispatch:
        response = client.post(
            "/api/agent/runs/observed-tool",
            json={
                "message": "查产品",
                "tool_id": "products",
                "action": "query",
                "params": {"keyword": "5003"},
                "output": output,
                "response": "已全部完成",
            },
        )
        assert response.status_code == 200, response.text
        reference = response.json()["data"]
        unknown = case in {"deep_unknown", "late_unknown"}
        assert reference["status"] == ("blocked" if unknown else "failed")
        # Reopen the durable repository before reading or attempting continuation.
        repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
        set_agent_run_repository_for_tests(repository)
        read = client.get(f"/api/agent/runs/{reference['run_id']}")
        assert read.status_code == 200, read.text
        stored = repository.get(reference["run_id"])
        assert stored.status == reference["status"]
        assert read.json()["data"]["status"] == stored.status
        assert stored.steps[0].output["success"] is False
        assert stored.tool_calls[0].status == "failed"
        assert stored.final_output["response"] != "已全部完成"
        cause, audit = stored.events[-2:]
        assert cause.event_type == f"run.{stored.status}"
        assert audit.event_type == "run.state_changed"
        assert audit.data["reason_event_id"] == cause.event_id
        assert audit.data["from_status"] is None
        assert audit.data["to_status"] == stored.status
        assert audit.data["trace_id"] == cause.data["trace_id"]
        if unknown:
            assert stored.steps[0].output["outcome"] == "unknown"
            assert stored.steps[0].output["retryable"] is False
            assert stored.metadata["recovery"]["state"] == "manual_reconciliation_required"
        before = stored.to_dict()
        assert client.post(f"/api/agent/runs/{stored.run_id}/retry", json={}).status_code == 409
        assert repository.get(stored.run_id).to_dict() == before
        assert get_task_execution_repository().get(stored.run_id) is None
        dispatch.assert_not_called()


def test_failed_observation_cannot_be_retried_as_an_execution_plan() -> None:
    get_agent_run_repository().clear()
    client = _client("u1")
    observed = client.post(
        "/api/agent/runs/observed-tool",
        json={
            "message": "查产品失败",
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "5003"},
            "output": {"success": False, "message": "network unavailable"},
        },
    )
    assert observed.status_code == 200
    reference = observed.json()["data"]
    assert reference["status"] == "failed"

    retry = client.post(f"/api/agent/runs/{reference['run_id']}/retry", json={})
    assert retry.status_code == 409
    assert "观察记录" in retry.json()["message"]


def test_approved_agent_run_without_source_evidence_stays_blocked(
    local_tools, trusted_actor, monkeypatch
) -> None:
    get_agent_run_repository().clear()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(user_id=17, role="admin")
    client = _client(actor=actor)
    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool"
    ) as mock_execute:
        queued = _seed_legacy_run(
            user_id=str(actor.user_id),
            write=True,
            runtime_context={**actor.context, "source": "route-continue-test"},
        )
        assert queued.status == "queued"
        waiting = _drain_background_run(queued.run_id)
        approval_response = client.get(f"/api/agent/runs/{waiting.run_id}").json()
        approval_grant = approval_response["approval"]["grant"]
        assert waiting.status == "waiting_user"
        mock_execute.assert_not_called()

        mock_execute.return_value = {"success": True, "message": "客户已写入"}
        continue_response = client.post(
            f"/api/agent/runs/{waiting.run_id}/continue",
            json={"approval_grant": approval_grant, "approved_by": "forged-approver"},
        )
        assert continue_response.json()["data"]["status"] == "queued"
        completed_run = _drain_background_run(waiting.run_id)

    assert continue_response.status_code == 202
    payload = continue_response.json()
    assert payload["success"] is True
    completed = completed_run.to_dict()
    assert completed["status"] == "blocked", completed["error"]
    assert completed["steps"][0]["status"] == "completed"
    assert completed["final_output"]["verification"]["accepted"] is False
    event_types = [event["event_type"] for event in completed["events"]]
    assert "step.approved" in event_types
    assert "tool.completed" not in event_types
    mock_execute.assert_called_once()


def test_agent_routes_require_authentication_and_enforce_ownership() -> None:
    get_agent_run_repository().clear()
    anonymous = _client(user_id=None)
    assert anonymous.get("/api/agent/runs").status_code == 401

    owner = _client("owner")
    created = _seed_legacy_run(user_id="owner").to_dict()
    assert owner.get(f"/api/agent/runs/{created['run_id']}").status_code == 200

    stranger = _client("stranger")
    assert stranger.get(f"/api/agent/runs/{created['run_id']}").status_code == 403
    assert stranger.get(f"/api/agent/runs/{created['run_id']}/events").status_code == 403
    assert stranger.get("/api/agent/runs").json()["count"] == 0


def test_continue_rejects_missing_mismatched_and_replayed_grants(
    local_tools, trusted_actor, monkeypatch
) -> None:
    get_agent_run_repository().clear()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(user_id=17, role="admin")
    owner = _client(actor=actor)
    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        return_value={"success": True},
    ) as execute:
        run_id = _seed_legacy_run(
            user_id=str(actor.user_id), runtime_context=actor.context, write=True
        ).run_id
        _drain_background_run(run_id)
        grant = owner.get(f"/api/agent/runs/{run_id}").json()["approval"]["grant"]
        second_grant = owner.get(f"/api/agent/runs/{run_id}").json()["approval"]["grant"]

        missing_grant = owner.post(f"/api/agent/runs/{run_id}/continue", json={})
        assert missing_grant.status_code == 403
        assert missing_grant.json()["message"] == ("approval_grant 无效、过期或与当前步骤不匹配")
        assert (
            _client("stranger")
            .post(f"/api/agent/runs/{run_id}/continue", json={"approval_grant": grant})
            .status_code
            == 403
        )
        approved = owner.post(
            f"/api/agent/runs/{run_id}/continue",
            json={"approval_grant": grant},
        )
        assert approved.status_code == 202
        assert approved.json()["execution"]["state"] == "queued"
        assert (
            owner.post(
                f"/api/agent/runs/{run_id}/continue",
                json={"approval_grant": second_grant},
            ).status_code
            == 403
        )
        completed = _drain_background_run(run_id)
        assert completed.status == "blocked"
        assert completed.final_output["verification"]["accepted"] is False
        assert len(completed.tool_calls) == 1
        finished = owner.post(
            f"/api/agent/runs/{run_id}/continue",
            json={"approval_grant": grant},
        )
        assert finished.status_code == 403
        assert "approval_grant" in finished.json()["message"]
        execution = get_task_execution_repository().get(run_id)
        assert execution is not None
        # The adapter ran once, but its bare success flag cannot prove the effect.
        assert execution.state == "unknown"
        assert execution.execution_count == 2
        execute.assert_called_once()


def test_approval_storage_failure_preserves_waiting_run_and_allows_retry(
    tmp_path, monkeypatch, local_tools, trusted_actor
):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator import approval_grant
    from app.application.agent_orchestrator.approval_consumption_repository import (
        SQLAlchemyApprovalConsumptionRepository,
    )

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(user_id=17, role="admin")
    owner = _client(actor=actor)
    engine = create_engine(f"sqlite:///{tmp_path / 'unmigrated.db'}")
    durable_repository = approval_grant._consumption_repository()
    unavailable_repository = SQLAlchemyApprovalConsumptionRepository(sessionmaker(bind=engine))
    try:
        with patch(
            "app.application.facades.tools_facade.execute_registered_workflow_tool",
            return_value={"success": True},
        ) as execute:
            run_id = _seed_legacy_run(
                user_id=str(actor.user_id), runtime_context=actor.context, write=True
            ).run_id
            _drain_background_run(run_id)
            grant = owner.get(f"/api/agent/runs/{run_id}").json()["approval"]["grant"]
            monkeypatch.setattr(
                approval_grant,
                "_consumption_repository",
                lambda: unavailable_repository,
            )
            with patch("app.fastapi_routes.domains.agent.agent_routes._enqueue_run") as enqueue:
                rejected = owner.post(
                    f"/api/agent/runs/{run_id}/continue", json={"approval_grant": grant}
                )
                assert rejected.status_code == 503
                assert rejected.json()["message"] == "审批存储暂时不可用，请稍后重试"
                enqueue.assert_not_called()
            assert get_agent_run_repository().get(run_id).status == "waiting_user"
            execute.assert_not_called()
            monkeypatch.setattr(
                approval_grant, "_consumption_repository", lambda: durable_repository
            )
            accepted = owner.post(
                f"/api/agent/runs/{run_id}/continue", json={"approval_grant": grant}
            )
            assert accepted.status_code == 202
            completed = _drain_background_run(run_id)
            assert completed.status == "blocked"
            assert completed.final_output["verification"]["accepted"] is False
            execute.assert_called_once()
    finally:
        engine.dispose()


@pytest.mark.parametrize("renew_session", [False, True])
def test_durable_http_approval_rolls_back_enqueue_failure_and_retries(
    tmp_path, monkeypatch, renew_session
):
    from sqlalchemy import create_engine
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.approval_grant import issue_approval_grant
    from app.application.agent_orchestrator.run_sql_repository import (
        SQLAlchemyAgentRunRepository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.db.models.agent_approval import AgentApprovalConsumption

    engine = create_engine(f"sqlite:///{tmp_path / 'http-atomic.db'}")
    factory = sessionmaker(bind=engine)
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    set_agent_run_repository_for_tests(runs)
    set_task_execution_repository_for_tests(queue)
    AgentApprovalConsumption.__table__.create(engine)
    run = AgentRun(
        user_id="owner",
        message="approve",
        status="waiting_user",
        steps=[
            AgentStep(
                node_id="node",
                tool_id="sales",
                action="create_order",
                status="waiting_user",
            )
        ],
    )
    previous_binding = {
        "session_row_id": 1,
        "user_id": "owner",
        "mod_id": "sales",
        "account_tenant_id": "",
        "account_role": "user",
    }
    if renew_session:
        run.metadata["runtime_context"] = {"_mod_authorization": previous_binding}
    runs.save(run)
    token = issue_approval_grant(run, principal_id="owner")["grant"]
    enqueue = queue.enqueue_in_session

    def interrupted(db, run, **kwargs):
        enqueue(db, run, **kwargs)
        db.flush()
        raise OperationalError("injected failure", {}, RuntimeError("interrupted"))

    try:
        replacement = {**previous_binding, "session_row_id": 2} if renew_session else None
        client = _client("owner", mod_authorization=replacement)
        with patch(
            "app.fastapi_routes.domains.agent.agent_routes.notify_agent_task_dispatcher"
        ) as notify:
            monkeypatch.setattr(queue, "enqueue_in_session", interrupted)
            failed = client.post(
                f"/api/agent/runs/{run.run_id}/continue", json={"approval_grant": token}
            )
            assert failed.status_code == 503
            notify.assert_not_called()
            assert runs.get(run.run_id).status == "waiting_user"
            if renew_session:
                assert (
                    runs.get(run.run_id).metadata["runtime_context"]["_mod_authorization"]
                    == previous_binding
                )
            assert queue.get(run.run_id) is None
            with factory() as db:
                assert db.query(AgentApprovalConsumption).count() == 0
            monkeypatch.setattr(queue, "enqueue_in_session", enqueue)
            accepted = client.post(
                f"/api/agent/runs/{run.run_id}/continue", json={"approval_grant": token}
            )
            assert accepted.status_code == 202
            notify.assert_called_once()
            assert runs.get(run.run_id).status == "queued"
            if renew_session:
                assert (
                    runs.get(run.run_id).metadata["runtime_context"]["_mod_authorization"]
                    == replacement
                )
            assert queue.get(run.run_id).state == "queued"
            with factory() as db:
                assert db.query(AgentApprovalConsumption).count() == 1
            replay = client.post(
                f"/api/agent/runs/{run.run_id}/continue", json={"approval_grant": token}
            )
            assert replay.status_code == 403
            notify.assert_called_once()
    finally:
        engine.dispose()


def test_approval_cannot_replace_persisted_tenant_and_does_not_consume_grant():
    from app.application.agent_orchestrator.approval_grant import issue_approval_grant

    run = AgentRun(
        user_id="owner",
        message="inbound",
        status="waiting_user",
        steps=[
            AgentStep(
                node_id="in",
                tool_id="inventory",
                action="stock_in",
                status="waiting_user",
                params={"product_id": 1, "warehouse_id": 1, "quantity": 50},
            )
        ],
    )
    run.metadata["runtime_context"] = {"tenant_id": "1"}
    get_agent_run_repository().save(run)
    token = issue_approval_grant(run, principal_id="owner")["grant"]
    client = _client("owner", tenant_id="1")
    with patch("app.fastapi_routes.domains.agent.agent_routes._enqueue_run") as enqueue:
        response = client.post(
            f"/api/agent/runs/{run.run_id}/continue",
            json={"approval_grant": token, "runtime_context": {"tenant_id": "2"}},
        )
        assert response.status_code == 400
        enqueue.assert_not_called()
        stored = get_agent_run_repository().get(run.run_id)
        assert stored.status == "waiting_user"
        assert stored.metadata["runtime_context"]["tenant_id"] == "1"
        retry = client.post(
            f"/api/agent/runs/{run.run_id}/continue", json={"approval_grant": token}
        )
        assert retry.status_code == 202
        enqueue.assert_called_once()


def test_resume_rejects_tenant_change_without_control_command():
    run = AgentRun(user_id="owner", message="paused", status="paused")
    run.metadata["runtime_context"] = {"tenant_id": "1"}
    repository = get_agent_run_repository()
    repository.save(run)
    before = repository.get(run.run_id).to_dict()
    with patch("app.fastapi_routes.domains.agent.agent_routes._enqueue_run") as enqueue:
        response = _client("owner", tenant_id="1").post(
            f"/api/agent/runs/{run.run_id}/resume",
            json={"runtime_context": {"tenant_id": "2"}},
        )
        assert response.status_code == 400
        assert response.json()["message"] == "不能更改任务的租户范围"
        enqueue.assert_not_called()
    assert repository.get(run.run_id).to_dict() == before
    assert repository.latest_task_control(run.run_id) is None


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", ""),
        ("get", "/events"),
        ("get", "/events/stream"),
        ("get", "/artifacts/private-artifact"),
        ("post", "/clarification"),
        ("post", "/pause"),
        ("post", "/cancel"),
        ("post", "/resume"),
        ("post", "/retry"),
        ("post", "/continue"),
    ],
)
@pytest.mark.parametrize("is_admin", [False, True])
@pytest.mark.parametrize(
    "actor,tenant",
    [("owner", "tenant-b"), ("other", "tenant-a"), ("other", "tenant-b")],
)
def test_run_scope_rejects_other_owner_or_tenant_even_for_admin(
    method, path, is_admin, actor, tenant
):
    run = AgentRun(
        user_id="owner",
        message="private task",
        status="failed" if path == "/events/stream" else "paused",
    )
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    repository = get_agent_run_repository()
    repository.save(run)
    before = repository.get(run.run_id).to_dict()
    response = _client(actor, tenant_id=tenant, is_admin=is_admin).request(
        method.upper(),
        f"/api/agent/runs/{run.run_id}{path}",
        json=({"step_id": "private-step", "parameters": {}} if method == "post" else None),
    )
    assert response.status_code == 403
    assert response.json()["message"] == "无权访问该 agent run"
    assert "private task" not in response.text
    assert repository.get(run.run_id).to_dict() == before
    assert repository.latest_task_control(run.run_id) is None

    assert get_task_execution_repository().get(run.run_id) is None


def test_run_list_filters_tenant_before_limit():
    repository = get_agent_run_repository()
    for tenant in ("tenant-a", "tenant-b"):
        run = AgentRun(user_id="owner", message=tenant)
        run.metadata["runtime_context"] = {"tenant_id": tenant}
        repository.save(run)
    response = _client("owner", tenant_id="tenant-a").get("/api/agent/runs?limit=1")
    assert response.status_code == 200
    assert [item["message"] for item in response.json()["data"]] == ["tenant-a"]


@pytest.mark.parametrize("tenant", ["", "verified"])
def test_create_task_uses_authenticated_tenant_only(tenant):
    response = _client("owner", tenant_id=tenant).post(
        "/api/agent/tasks",
        json={
            "task_id": "tenant-binding",
            "title": "客户查询",
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "示例"},
            "runtime_context": {"tenant_id": "forged", "source": "test"},
        },
    )
    assert response.status_code == 202
    run = get_agent_run_repository().get(response.json()["data"]["run_id"])
    context = run.metadata["runtime_context"]
    assert context.get("tenant_id", "") == tenant
    assert context["source"] == "test"


def test_create_agent_run_validates_request_body() -> None:
    get_agent_run_repository().clear()
    client = _client()

    missing_message = client.post("/api/agent/runs", json={"user_id": "u1"})
    assert missing_message.status_code == 400
    assert missing_message.json()["success"] is False

    bad_context = client.post(
        "/api/agent/runs",
        json={"message": "查库存", "runtime_context": ["bad"]},
    )
    assert bad_context.status_code == 400
    assert bad_context.json()["success"] is False


def test_agent_routes_do_not_expose_internal_exception_details() -> None:
    secret = "Traceback: database password=do-not-expose"
    repository = get_agent_run_repository()
    repository.clear()
    run = AgentRun(user_id="u1", message="执行任务", status="failed", error=secret)
    run.steps.append(
        AgentStep(
            node_id="n1",
            tool_id="products",
            action="query",
            status="failed",
            error=secret,
            output={"success": False, "error": secret},
        )
    )
    run.tool_calls.append(
        ToolCall(
            step_id=run.steps[0].step_id,
            node_id="n1",
            tool_id="products",
            action="query",
            status="failed",
            error=secret,
        )
    )
    run.add_event("run.failed", "Agent run 失败", {"error": secret})
    repository.save(run)

    client = _client()
    with patch(
        "app.application.agent_runtime.gateway.run_runtime_task",
        return_value={"run_id": run.run_id, "ok": False, "execution_state": "failed"},
    ):
        response = client.post("/api/agent/runs", json={"message": "执行任务"})

    assert response.status_code == 409
    assert secret not in response.text
    payload = response.json()["data"]
    assert payload["error"] == "Agent 执行失败，详细信息已记录"
    assert payload["steps"][0]["output"]["error"] == "Agent 执行失败，详细信息已记录"
    assert payload["events"][0]["data"]["error"] == "Agent 执行失败，详细信息已记录"

    repository.save(run)
    list_response = client.get("/api/agent/runs")
    events_response = client.get(f"/api/agent/runs/{run.run_id}/events")
    assert secret not in list_response.text
    assert secret not in events_response.text


def test_agent_route_internal_failure_returns_stable_public_message() -> None:
    client = _client()
    with patch(
        "app.application.agent_runtime.gateway.run_runtime_task",
        side_effect=ConnectionError("Traceback: database password=do-not-expose"),
    ):
        response = client.post("/api/agent/runs", json={"message": "执行任务"})

    assert response.status_code == 500
    assert response.json() == {
        "success": False,
        "message": "Agent 服务暂时不可用，请稍后重试",
    }


def test_pause_resume_and_cancel_historical_run(
    local_tools, trusted_actor, monkeypatch, route_read_source
) -> None:
    get_agent_run_repository().clear()
    clear_run_controls_for_tests()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(user_id=17, role="admin")
    client = _client(actor=actor)
    source_output, source_reads = route_read_source(actor, "products", [], "XG-5003")
    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        return_value=source_output,
    ) as execute:
        created = _seed_legacy_run(
            user_id=str(actor.user_id), runtime_context=actor.context, enqueue=False
        ).to_dict()
        paused = client.post(f"/api/agent/runs/{created['run_id']}/pause").json()["data"]
        assert paused["status"] == "paused"
        execute.assert_not_called()

        resumed_response = client.post(
            f"/api/agent/runs/{created['run_id']}/resume",
            json={"runtime_context": {"source": "resume-test"}},
        )
        assert resumed_response.status_code == 202
        assert resumed_response.json()["data"]["status"] == "queued"
        resumed = _drain_background_run(created["run_id"]).to_dict()
        assert resumed["status"] == "completed"
        assert resumed["tool_calls"][0]["metadata"]["verification"]["status"] == "verified"
        assert source_reads == [(actor.tenant_id, "XG-5003", 1, 20)]
        execute.assert_called_once()

        second = _seed_legacy_run(
            user_id=str(actor.user_id), runtime_context=actor.context, enqueue=False
        ).to_dict()
        cancelled = client.post(f"/api/agent/runs/{second['run_id']}/cancel").json()["data"]
        assert cancelled["status"] == "cancelled"
        assert cancelled["steps"][0]["status"] == "skipped"
        assert cancelled["final_output"]["cancelled"] is True


def test_retry_agent_run_preserves_original_plan_and_task_identity(
    local_tools, trusted_actor, monkeypatch
) -> None:
    repository = get_agent_run_repository()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(user_id=17, role="admin")
    client = _client(actor=actor)
    created = client.post(
        "/api/agent/tasks",
        json={
            "task_id": "conversation-42",
            "title": "库存核对任务",
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "库存"},
        },
    ).json()["data"]
    grant = client.get(f"/api/agent/runs/{created['run_id']}").json()["approval"]["grant"]
    approved = client.post(
        f"/api/agent/runs/{created['run_id']}/continue", json={"approval_grant": grant}
    )
    assert approved.status_code == 202
    assert approved.json()["data"]["status"] == "queued"
    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        return_value={
            "success": False,
            "error_code": "query_failed",
            "message": "原查询失败",
        },
    ) as original_execute:
        original = _drain_background_run(created["run_id"])
    assert original.status == "failed", original.error
    assert original.steps[0].status == "failed"
    original_execute.assert_called_once()
    with patch("app.application.facades.tools_facade.execute_registered_workflow_tool") as execute:
        response = client.post(
            f"/api/agent/runs/{original.run_id}/retry",
            json={
                "runtime_context": {
                    "task_id": "other-task",
                    "conversation_id": "other-chat",
                },
            },
        )
        replay = client.post(f"/api/agent/runs/{original.run_id}/retry", json={})
    assert response.status_code == replay.status_code == 200, (response.text, replay.text)
    assert response.json()["data"]["run_id"] == replay.json()["data"]["run_id"] == original.run_id
    retried = repository.get(original.run_id)
    assert retried.metadata["task_context"] == original.metadata["task_context"]
    assert retried.metadata["plan"] == original.metadata["plan"]
    assert retried.steps[0].step_id == original.steps[0].step_id
    assert retried.status == get_task_execution_repository().get(original.run_id).state == "queued"
    assert len(repository.list_recent(user_id=str(actor.user_id))) == 1
    execute.assert_not_called()


def test_retry_agent_run_rejects_non_terminal_task() -> None:
    repository = get_agent_run_repository()
    repository.clear()
    run = AgentRun(user_id="owner", message="仍在运行", status="running")
    repository.save(run)

    response = _client("owner").post(f"/api/agent/runs/{run.run_id}/retry", json={})

    assert response.status_code == 409
    assert "可续跑" in response.json()["message"]


def test_retry_does_not_expose_internal_validation_exception() -> None:
    repository = get_agent_run_repository()
    run = repository.save(AgentRun(user_id="owner", message="retry", status="failed"))
    with patch.object(
        AgentOrchestrator,
        "retry_run",
        side_effect=ValueError("sqlite secret-path internal-table"),
    ):
        response = _client("owner").post(f"/api/agent/runs/{run.run_id}/retry", json={})
    assert response.status_code == 409
    assert "核对原任务" in response.json()["message"]
    assert "sqlite" not in response.text and "secret-path" not in response.text


def test_retry_does_not_restart_cancelled_original_task() -> None:
    repository = get_agent_run_repository()
    run = repository.save(AgentRun(user_id="owner", message="cancelled", status="cancelled"))
    with patch.object(AgentOrchestrator, "retry_run") as retry:
        response = _client("owner").post(f"/api/agent/runs/{run.run_id}/retry", json={})
    assert response.status_code == 409
    retry.assert_not_called()
    assert repository.get(run.run_id).status == "cancelled"


def test_get_agent_run_returns_404_for_missing_run() -> None:
    get_agent_run_repository().clear()
    client = _client()

    response = client.get("/api/agent/runs/run_missing")

    assert response.status_code == 404
    assert response.json()["success"] is False

    events_response = client.get("/api/agent/runs/run_missing/events")
    assert events_response.status_code == 404
    assert events_response.json()["success"] is False


def test_unified_task_requires_approval_and_deduplicates_execution(
    local_tools, trusted_actor, monkeypatch
) -> None:
    repository = get_agent_run_repository()
    repository.clear()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(user_id=17, role="admin")
    client = _client(actor=actor)
    body = {
        "task_id": "chat-shipment-001",
        "title": "生成客户甲发货单",
        "message": "给客户甲生成一张发货单",
        "tool_id": "shipment_orders",
        "action": "generate",
        "params": {
            "unit_name": "客户甲",
            "products": [{"model_number": "A-01", "quantity": 2}],
        },
        "runtime_context": {"conversation_id": "chat-001"},
    }

    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        return_value={
            "success": True,
            "message": "发货单已生成",
            "order_id": 41,
            "file_path": "/tmp/shipment-41.docx",
        },
    ) as execute:
        created = client.post("/api/agent/tasks", json=body)
        assert created.status_code == 202
        created_payload = created.json()
        run = created_payload["data"]
        assert run["status"] == "waiting_user"
        assert run["steps"][0]["status"] == "waiting_user"
        assert created_payload["capabilities"]["approve"] is True
        assert created_payload["capabilities"]["pause"] is True
        assert created_payload["deduplicated"] is False
        execute.assert_not_called()

        paused = client.post(f"/api/agent/runs/{run['run_id']}/pause").json()
        assert paused["data"]["status"] == "paused"
        assert paused["capabilities"]["resume"] is True

        resumed = client.post(f"/api/agent/runs/{run['run_id']}/resume", json={}).json()
        assert resumed["data"]["status"] == "waiting_user"
        assert resumed["capabilities"]["approve"] is True
        execute.assert_not_called()

        approval_grant = resumed["approval"]["grant"]
        approved = client.post(
            f"/api/agent/runs/{run['run_id']}/continue",
            json={"approval_grant": approval_grant},
        )
        assert approved.status_code == 202
        assert approved.json()["data"]["status"] == "queued"
        completed = _drain_background_run(run["run_id"]).to_dict()
        assert completed["status"] == "blocked"
        assert completed["tool_calls"][0]["status"] == "completed"
        assert completed["tool_calls"][0]["output"]["order_id"] == 41
        assert completed["final_output"]["verification"]["accepted"] is False
        assert "step.approved" in [event["event_type"] for event in completed["events"]]
        execute.assert_called_once()
        assert execute.call_args.args[:2] == ("shipment_orders", "generate")
        assert execute.call_args.args[2]["unit_name"] == "客户甲"
        assert execute.call_args.args[2]["products"] == [{"model_number": "A-01", "quantity": 2}]
        assert isinstance(execute.call_args.args[2]["_runtime_context"], dict)

        duplicate = client.post("/api/agent/tasks", json=body)
        assert duplicate.status_code == 200
        assert duplicate.json()["deduplicated"] is True
        assert duplicate.json()["data"]["run_id"] == run["run_id"]
        execute.assert_called_once()

    mismatched = client.post(
        "/api/agent/tasks",
        json={**body, "params": {"unit_name": "客户乙", "products": [{"quantity": 1}]}},
    )
    assert mismatched.status_code == 409


def test_cancelled_unstarted_shipment_can_be_previewed_again_without_execution(
    local_tools,
) -> None:
    client = _client("task-owner")
    body = {
        "task_id": "shipment-preview-original",
        "title": "发货预演",
        "tool_id": "shipment_orders",
        "action": "generate",
        "params": {
            "unit_name": "客户甲",
            "order_number": "SO-original",
            "products": [{"model_number": "A-01", "quantity": 1}],
        },
    }
    with patch("app.application.facades.tools_facade.execute_registered_workflow_tool") as execute:
        original = client.post("/api/agent/tasks", json=body).json()["data"]
        duplicate = client.post("/api/agent/tasks", json=body).json()
        assert duplicate["deduplicated"] is True
        assert duplicate["data"]["run_id"] == original["run_id"]
        assert duplicate["data"]["status"] == "waiting_user"
        changed = {**body, "params": {**body["params"], "order_number": "SO-revised"}}
        assert client.post("/api/agent/tasks", json=changed).status_code == 409

        cancelled = client.post(f"/api/agent/runs/{original['run_id']}/cancel").json()["data"]
        assert cancelled["status"] == "cancelled"
        assert cancelled["tool_calls"] == []
        assert cancelled["steps"]
        for step in cancelled["steps"]:
            assert step["status"] == "skipped"
            assert not any(
                step.get(key) for key in ("started_at", "finished_at", "attempt_count", "output")
            )
        assert not cancelled["final_output"].get("node_outputs")
        assert (cancelled["metadata"].get("execution") or {}).get("state") != "active"

        revised = client.post(
            "/api/agent/tasks", json={**changed, "task_id": "shipment-preview-revised"}
        ).json()["data"]
        assert revised["run_id"] != original["run_id"]
        assert revised["status"] == "waiting_user"
        assert revised["steps"][0]["params"]["order_number"] == "SO-revised"
        assert (
            client.get(f"/api/agent/runs/{original['run_id']}").json()["data"]["status"]
            == "cancelled"
        )
        execute.assert_not_called()


def test_cancelled_task_requires_an_explicit_new_business_request() -> None:
    repository = get_agent_run_repository()
    client = _client("task-owner")
    body = {
        "task_id": "cancelled-customer-query",
        "title": "客户查询任务",
        "tool_id": "customers",
        "action": "query",
        "params": {"keyword": "客户乙"},
    }
    created = client.post("/api/agent/tasks", json=body).json()["data"]
    cancelled = client.post(f"/api/agent/runs/{created['run_id']}/cancel").json()["data"]
    assert cancelled["status"] == "cancelled"
    before = repository.get(created["run_id"]).to_dict()
    with patch("app.application.facades.tools_facade.execute_registered_workflow_tool") as execute:
        retried = client.post(f"/api/agent/runs/{created['run_id']}/retry", json={})
    assert retried.status_code == 409
    assert "新任务" in retried.json()["message"]
    assert repository.get(created["run_id"]).to_dict() == before
    assert len(repository.list_recent(user_id="task-owner")) == 1
    execute.assert_not_called()


def test_task_ssot_lists_details_and_archives_per_tenant() -> None:
    repository = get_agent_run_repository()
    repository.clear()
    client = _client("task-owner", tenant_id="tenant-a")
    body = {
        "task_id": "task-monthly-report",
        "title": "生成月度经营报告",
        "tool_id": "customers",
        "action": "query",
        "params": {"keyword": "客户甲"},
    }

    created = client.post("/api/agent/tasks", json=body)
    assert created.status_code == 202
    run = created.json()["data"]

    listing = client.get("/api/agent/tasks")
    assert listing.status_code == 200
    assert listing.json()["count"] == 1
    task = listing.json()["data"][0]
    assert task["task_id"] == body["task_id"]
    assert task["tenant_id"] == "tenant-a"
    assert task["attention_state"] == "approval_required"
    assert task["approval_required"] is True
    assert task["unread_count"] == 0
    assert task["conversation_id"] == body["task_id"]
    assert task["workspace_id"] == body["task_id"]
    assert task["active_run_id"] == run["run_id"]
    assert task["active_run"]["run_id"] == run["run_id"]
    assert task["capabilities"]["approve"] is True
    assert task["progress"]["percent"] == 0
    assert task["progress"]["stage"] == "等待审批或用户确认"
    assert task["progress"]["total_units"] == 1

    detail = client.get(f"/api/agent/tasks/{body['task_id']}")
    assert detail.status_code == 200
    assert detail.json()["data"]["run_count"] == 1
    assert len(detail.json()["data"]["runs"]) == 1

    assert client.post(f"/api/agent/tasks/{body['task_id']}/archive").status_code == 409

    cancelled = client.post(f"/api/agent/runs/{run['run_id']}/cancel")
    assert cancelled.status_code == 200
    archived = client.post(f"/api/agent/tasks/{body['task_id']}/archive")
    assert archived.status_code == 200
    assert archived.json()["data"]["archived_at"]
    assert client.get("/api/agent/tasks").json()["count"] == 0
    archived_listing = client.get(
        "/api/agent/tasks",
        params={"include_archived": True},
    ).json()
    assert archived_listing["count"] == 1

    tenant_b_client = _client("task-owner", tenant_id="tenant-b")
    assert tenant_b_client.get(f"/api/agent/tasks/{body['task_id']}").status_code == 404
    tenant_b_created = tenant_b_client.post("/api/agent/tasks", json=body)
    assert tenant_b_created.status_code == 202
    assert tenant_b_client.get("/api/agent/tasks").json()["count"] == 1
    assert client.get("/api/agent/tasks").json()["count"] == 0


def test_completed_workspace_result_is_durably_marked_read_per_tenant(
    local_tools, trusted_actor, monkeypatch, route_read_source
) -> None:
    repository = get_agent_run_repository()
    repository.clear()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(user_id=17, tenant_id=7, role="admin")
    client = _client(actor=actor)
    source_output, source_reads = route_read_source(
        actor, "customers", [{"name": "客户B"}], "客户B"
    )
    body = {
        "task_id": "workspace-result-001",
        "title": "客户B销售结果",
        "tool_id": "customers",
        "action": "query",
        "params": {"keyword": "客户B"},
    }
    created = client.post("/api/agent/tasks", json=body).json()["data"]
    grant = client.get(f"/api/agent/runs/{created['run_id']}").json()["approval"]["grant"]
    approved = client.post(
        f"/api/agent/runs/{created['run_id']}/continue", json={"approval_grant": grant}
    )
    assert approved.status_code == 202
    assert approved.json()["data"]["status"] == "queued"
    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        return_value=source_output,
    ) as execute:
        run = _drain_background_run(created["run_id"])
    assert run.status == "completed", run.error
    assert run.steps[0].status == run.tool_calls[0].status == "completed"
    assert run.tool_calls[0].metadata["verification"]["status"] == "verified"
    assert run.tool_calls[0].output["data"] == [{"name": "客户B"}]
    assert source_reads == [(actor.tenant_id, "客户B", 1, 20)]
    execute.assert_called_once()

    unread = client.get("/api/agent/tasks").json()["data"][0]
    assert unread["attention_state"] == "result_unread"
    assert unread["unread_count"] == 1

    marked = client.post(f"/api/agent/tasks/{body['task_id']}/read")
    assert marked.status_code == 200
    assert marked.json()["data"]["attention_state"] == ""
    assert marked.json()["data"]["unread_count"] == 0
    assert marked.json()["data"]["metadata"]["read_at"]
    assert client.post(f"/api/agent/tasks/{body['task_id']}/read").status_code == 200
    persisted = client.get("/api/agent/tasks").json()["data"][0]
    assert persisted["attention_state"] == ""
    assert persisted["unread_count"] == 0
    assert (
        _client(str(actor.user_id), tenant_id="other-tenant")
        .post(f"/api/agent/tasks/{body['task_id']}/read")
        .status_code
        == 404
    )


def test_task_center_stream_emits_tenant_scoped_snapshot() -> None:
    client = _client("task-owner", tenant_id="tenant-a")
    created = client.post(
        "/api/agent/tasks",
        json={
            "task_id": "stream-task",
            "title": "流式任务",
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "客户甲"},
        },
    )
    assert created.status_code == 202
    assert (
        _client("task-owner", tenant_id="tenant-b")
        .post(
            "/api/agent/tasks",
            json={
                "task_id": "other-tenant-task",
                "title": "其它租户任务",
                "tool_id": "customers",
                "action": "query",
                "params": {"keyword": "客户乙"},
            },
        )
        .status_code
        == 202
    )

    streamed = client.get("/api/agent/tasks/events/stream", params={"once": True})

    assert streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("text/event-stream")
    assert "event: task.snapshot" in streamed.text
    assert '"task_id": "stream-task"' in streamed.text
    assert '"progress": {' in streamed.text
    assert '"stage": "等待审批或用户确认"' in streamed.text
    assert "other-tenant-task" not in streamed.text
    assert "event: stream.closed" in streamed.text
    runtime = client.get("/api/agent/task-runtime")
    assert runtime.status_code == 200
    assert runtime.json()["data"]["max_workers"] == 4
    assert runtime.json()["data"]["active_count"] == 0
    assert runtime.json()["data"]["progress"] == {
        "task_count": 1,
        "active_count": 0,
        "attention_count": 1,
        "completed_count": 0,
        "overall_percent": 0,
    }


@pytest.mark.parametrize(
    "case,approval,attention",
    [
        ("pending", "pending", "approval_required"),
        ("partial_dimensions", "pending", "approval_required"),
        ("current_dimensions", "pending", "approval_required"),
        ("clarification", "not_required", "input_required"),
        ("generic_wait", "not_required", ""),
        ("read", "not_required", ""),
        ("cancelled", "not_required", ""),
        ("missing", "unknown", ""),
        ("foreign_tenant", "unknown", ""),
        ("foreign_user", "unknown", ""),
        ("foreign_task", "unknown", ""),
        ("foreign_mod", "unknown", ""),
        ("old_attempt", "unknown", ""),
    ],
    ids=lambda value: value if value not in {"pending", "unknown", "not_required", ""} else None,
)
def test_legacy_sql_task_read_projection(tmp_path, case, approval, attention):
    from dataclasses import asdict

    from sqlalchemy import create_engine, event, select
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_models import AgentTask
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord
    from app.domain.task_lifecycle.results import STATE_DIMENSION_FIELDS

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy-task.db'}")
    factory = sessionmaker(bind=engine)
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    set_agent_run_repository_for_tests(runs)
    set_task_execution_repository_for_tests(queue)
    runs.list_tasks(user_id="u1")
    queue.list_for_run_ids(["legacy-run"])
    status = {"read": "completed", "cancelled": "cancelled"}.get(case, "waiting_user")
    run = AgentRun(user_id="u1", message="原审批步骤", status=status)
    run.metadata = {
        "task_context": {"task_id": "legacy-task", "attempt": 1},
        "runtime_context": {"tenant_id": "7", "_mod_authorization": {"mod_id": "mod-a"}},
    }
    step = AgentStep(node_id="original", tool_id="customers", action="create", risk="high")
    step.status = {"read": "completed", "cancelled": "skipped"}.get(case, "waiting_user")
    if case == "clarification":
        step.tool_id, step.action = "clarify", "ask"
    elif case == "generic_wait":
        step.risk = "low"
    run.steps = [step]
    task = AgentTask(
        task_id="legacy-task",
        user_id="u1",
        tenant_id="7",
        title="升级前已有任务",
        status=status,
        attention_state="" if case in {"read", "cancelled"} else "approval_required",
        active_run_id=run.run_id,
        root_run_id=run.run_id,
        conversation_id="original-conversation",
        metadata={"read_at": "2026-01-01T01:02:03Z"} if case == "read" else {},
    )
    if case == "partial_dimensions":
        task.metadata["state_dimensions"] = {"execution_status": "waiting"}
    elif case == "current_dimensions":
        task.metadata["state_dimensions"] = run_state_dimensions(run)
    elif case == "missing":
        task.active_run_id = "missing-current-run"
    elif case == "foreign_tenant":
        run.metadata["runtime_context"]["tenant_id"] = "other-tenant"
    elif case == "foreign_user":
        run.user_id = "other-user"
    elif case in {"foreign_task", "foreign_mod"}:
        run.metadata["task_context"]["task_id"] = "other-task"
        if case == "foreign_mod":
            run.metadata["runtime_context"]["_mod_authorization"]["mod_id"] = "other-mod"
    elif case == "old_attempt":
        task.attempt = 2
    payload = run.to_dict()
    for key in (*STATE_DIMENSION_FIELDS, "state_protocol"):
        payload.pop(key, None)
    with factory.begin() as db:
        db.add(
            AgentRunRecord(
                run_id=run.run_id,
                user_id=run.user_id,
                status=run.status,
                message=run.message,
                payload_json=json.dumps(payload),
                created_at=run.created_at,
                updated_at=run.updated_at,
            )
        )
        # Seed the pre-upgrade SQL row directly; save(run)/task_from_run would
        # already persist the new dimensions and hide this compatibility seam.
        records = [task]
        if case in {"foreign_task", "foreign_mod"}:
            records.append(
                AgentTask(task_id="other-task", user_id="u1", tenant_id="7", title="other")
            )
        for record in records:
            values = asdict(record)
            values["metadata_json"] = json.dumps(values.pop("metadata"))
            db.add(AgentTaskRecord(**values))

    def stored_rows():
        with engine.connect() as connection:
            return tuple(
                connection.execute(select(model.__table__)).all()
                for model in (AgentRunRecord, AgentTaskRecord)
            )

    before = stored_rows()
    writes = []
    event.listen(
        engine,
        "before_cursor_execute",
        lambda conn, cursor, statement, *args: (
            writes.append(statement)
            if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}
            else None
        ),
    )
    client = _client(tenant_id="7", mod_authorization={"mod_id": "mod-a"})
    with patch.object(AgentOrchestrator, "execute_dispatched_run") as execute:
        detail = client.get("/api/agent/tasks/legacy-task")
        listing = client.get("/api/agent/tasks")
        if case == "current_dimensions":
            with patch.object(
                SQLAlchemyAgentRunRepository,
                "get",
                side_effect=AssertionError("modern SSE must not refetch runs"),
            ):
                streamed = client.get("/api/agent/tasks/events/stream?once=true")
        else:
            streamed = client.get("/api/agent/tasks/events/stream?once=true")
        execute.assert_not_called()
    assert detail.status_code == listing.status_code == streamed.status_code == 200
    snapshot = json.loads(
        next(line[6:] for line in streamed.text.splitlines() if line.startswith("data: ["))
    )
    views = [
        detail.json()["data"],
        *(
            next(item for item in rows if item["task_id"] == task.task_id)
            for rows in (listing.json()["data"], snapshot)
        ),
    ]
    for view in views:
        assert view["approval_status"] == approval
        assert view["approval_required"] is (approval == "pending")
        assert view["attention_state"] == attention
        assert view["status"] == task.status
        assert view["active_run_id"] == task.active_run_id
        assert view["attempt"] == task.attempt
        assert view["unread_count"] == 0
        assert view["metadata"].get("read_at") == task.metadata.get("read_at")
    if approval == "unknown":
        for view in views[:2]:
            assert view["active_run"] is None
            assert view["capabilities"] == {}
    else:
        assert views[0]["capabilities"]["approve"] is (approval == "pending")
    assert stored_rows() == before
    assert writes == []
    engine.dispose()


@pytest.mark.parametrize(
    "error_code", ["needs_verification", "retries_exhausted", "worker_incomplete_state"]
)
@pytest.mark.parametrize("run_status", ["running", "completed"])
def test_queue_recovery_stop_projects_consistently_without_overwriting_receipts(
    tmp_path, error_code, run_status
):
    from datetime import datetime, timedelta

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.run_sql_repository import (
        SQLAlchemyAgentRunRepository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS

    engine = create_engine(f"sqlite:///{tmp_path / 'recovery-projection.db'}")
    factory = sessionmaker(bind=engine)
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    set_agent_run_repository_for_tests(runs)
    set_task_execution_repository_for_tests(queue)
    run = AgentRun(user_id="u1", message="保留已确认结果", status=run_status)
    run.metadata["task_context"] = {"task_id": "recovery-projection"}
    run.final_output = {"business_result": {"receipt_id": "confirmed-part", "rows_written": 3}}
    run.steps = [
        AgentStep(
            node_id="confirmed",
            tool_id="products",
            action="query",
            status="completed",
            output={"success": True, "receipt_id": "confirmed-part"},
        )
    ]
    runs.save(run)
    before = runs.get(run.run_id).to_dict()
    task_before = runs.get_task(user_id="u1", task_id="recovery-projection").to_dict()
    queued = queue.enqueue(run)
    now = datetime.fromisoformat(queued.available_at)
    lease_seconds = 30 if error_code == "worker_incomplete_state" else 1
    assert (
        claim := queue.claim("expired-worker", lease_seconds=lease_seconds, now=now.isoformat())
    ) is not None
    if error_code == "worker_incomplete_state":
        assert queue.finish(
            run.run_id,
            "expired-worker",
            "unknown",
            error_code=error_code,
            execution_count=claim.execution_count,
        )
    elif error_code == "needs_verification":
        queue.mark_open_effect(
            run.run_id,
            "unconfirmed-next-write",
            execution_count=claim.execution_count,
            owner_id="expired-worker",
        )
    else:
        for attempt in range(1, DEFAULT_MAX_ATTEMPTS):
            assert (
                queue.claim(
                    f"worker-{attempt}",
                    lease_seconds=1,
                    now=(now + timedelta(seconds=attempt * 2)).isoformat(),
                )
                is not None
            )
    assert (
        queue.claim(
            "replacement",
            lease_seconds=1,
            now=(now + timedelta(seconds=20)).isoformat(),
        )
        is None
    )
    settled_code = "needs_verification" if error_code == "worker_incomplete_state" else error_code
    assert queue.get(run.run_id).last_error_code == settled_code
    expected = (
        "completed"
        if run_status == "completed"
        else "unknown"
        if settled_code == "needs_verification"
        else "failed"
    )
    client = _client()
    with patch.object(AgentOrchestrator, "execute_dispatched_run") as execute:
        run_response = client.get(f"/api/agent/runs/{run.run_id}").json()
        run_listing = client.get("/api/agent/runs").json()["data"][0]
        task = client.get("/api/agent/tasks/recovery-projection").json()["data"]
        listing = client.get("/api/agent/tasks").json()["data"][0]
        streamed = client.get("/api/agent/tasks/events/stream?once=true").text
        snapshot = json.loads(
            next(line[6:] for line in streamed.splitlines() if line.startswith("data: ["))
        )[0]
        overview = client.get("/api/agent/task-runtime").json()["data"]["progress"]
        execute.assert_not_called()
    assert run_response["data"]["status"] == expected
    assert run_listing["status"] == expected
    assert run_response["data"]["final_output"] == before["final_output"]
    assert run_response["data"]["steps"] == before["steps"]
    assert run_response["capabilities"]["retry"] is False
    for payload in (task, listing, snapshot):
        assert payload["status"] == payload["progress"]["status"] == expected
        assert payload["execution"]["last_error_code"] == settled_code
        assert payload["metadata"]["business_result"] == before["final_output"]["business_result"]
        assert payload["progress"]["completed_units"] == 1
        assert (
            payload["attention_state"]
            == {"completed": "result_unread", "unknown": "blocked", "failed": "failed"}[expected]
        )
    assert task["active_run"]["status"] == task["runs"][0]["status"] == expected
    assert task["capabilities"]["retry"] is False
    if expected == "unknown":
        assert (
            run_response["data"]["metadata"]["recovery"]["state"]
            == "manual_reconciliation_required"
        )
    assert overview["active_count"] == 0
    assert overview["attention_count"] == int(expected != "completed")
    assert overview["completed_count"] == int(expected == "completed")
    assert runs.get(run.run_id).to_dict() == before
    assert runs.get_task(user_id="u1", task_id="recovery-projection").to_dict() == task_before
    engine.dispose()


def test_task_control_command_survives_process_local_control_reset() -> None:
    repository = get_agent_run_repository()
    repository.clear()
    clear_run_controls_for_tests()
    run = AgentRun(user_id="task-owner", message="长任务", status="running")
    run.metadata["runtime_context"] = {"task_id": "durable-control-task"}
    run.metadata["execution"] = {"state": "active"}
    run.metadata["task_context"] = {
        "task_id": "durable-control-task",
        "title": "长任务",
        "root_run_id": run.run_id,
        "attempt": 1,
    }
    repository.save(run)

    orchestrator = AgentOrchestrator(repository=repository)
    paused = orchestrator.pause_run(run.run_id, requested_by="task-owner")
    assert paused is not None
    assert paused.status == "running"
    assert paused.metadata["control_request"]["status"] == "requested"
    command = repository.latest_task_control(run.run_id)
    assert command is not None
    assert command.action == "pause"
    assert command.status == "requested"

    clear_run_controls_for_tests()
    worker_snapshot = repository.get(run.run_id)
    assert worker_snapshot is not None
    assert worker_snapshot.status == "running"
    assert "control_request" not in worker_snapshot.metadata
    assert (
        AgentOrchestrator(repository=repository)._apply_requested_control(worker_snapshot) is True
    )
    applied = repository.latest_task_control(run.run_id)
    assert applied is not None
    assert applied.command_id == command.command_id
    assert applied.status == "applied"
    assert applied.applied_at
    persisted = repository.get(run.run_id)
    assert persisted is not None
    assert persisted.status == "paused"


def test_clarification_answer_is_bound_validated_and_does_not_approve_write():
    from app.application.workflow.clarification_node import build_clarify_node
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    plan = PlanGraph(
        plan_id="input",
        intent="create",
        nodes=[
            build_clarify_node(
                "请提供客户",
                ambient={
                    "target_node_id": "create",
                    "clarification": {
                        "reason": "missing_required",
                        "missing_fields": ["unit_name"],
                    },
                },
            ),
            WorkflowNode(
                node_id="create",
                tool_id="customers",
                action="create",
                params={},
            ),
        ],
    )
    run = AgentOrchestrator().start_run_from_plan(user_id="u1", message="新增产品", plan=plan)
    step_id = run.steps[0].step_id
    url = f"/api/agent/runs/{run.run_id}/clarification"
    original = get_agent_run_repository().get(run.run_id).to_dict()
    for parameters in (
        {},
        {"unit_name": ""},
        {"name_or_model": "changed"},
        {"_runtime_context": {"tenant_id": 99}},
    ):
        response = _client().post(url, json={"step_id": step_id, "parameters": parameters})
        assert response.status_code == 400
        assert get_agent_run_repository().get(run.run_id).to_dict() == original
    denied = _client("someone-else").post(
        url, json={"step_id": step_id, "parameters": {"unit_name": "客户甲"}}
    )
    assert denied.status_code in {403, 404}
    response = _client().post(url, json={"step_id": step_id, "parameters": {"unit_name": "客户甲"}})
    assert response.status_code == 202, response.text
    with patch("app.application.facades.tools_facade.execute_registered_workflow_tool") as execute:
        resumed = _drain_background_run(run.run_id)
        execute.assert_not_called()
    assert resumed.steps[0].status == "completed"
    assert resumed.steps[1].params == {"unit_name": "客户甲"}
    assert resumed.steps[1].status == "waiting_user"
    assert resumed.status == "waiting_user"
    repeated = _client().post(url, json={"step_id": step_id, "parameters": {"unit_name": "客户乙"}})
    assert repeated.status_code == 400


def test_exported_spreadsheet_download_checks_owner_and_file_content(
    tmp_path, monkeypatch, trusted_actor
):
    import json
    from io import BytesIO

    from openpyxl import load_workbook

    from app.application.agent_orchestrator.artifact_files import artifact_path
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.run_models import artifact_from_dict
    from app.domain.shared_services.tools_workflow_erp import _registered_router_reports

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    actor = trusted_actor(role="admin")
    other = trusted_actor(role="user", tenant_id=actor.tenant_id)
    params = {"report_type": "sales", "data": [{"product_name": "产品甲", "amount": 125.5}]}
    step = AgentStep(node_id="export", tool_id="reports", action="export", params=params)
    run = AgentRun(
        user_id=str(actor.user_id),
        message="导出销售报表",
        status="completed",
        steps=[step],
        metadata={"runtime_context": dict(actor.context)},
    )
    call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id="reports",
        action="export",
        params=params,
    )
    exported = _registered_router_reports(
        "export",
        params,
        {
            **actor.context,
            "run_id": run.run_id,
            "step_id": step.step_id,
            "node_id": step.node_id,
            "call_id": call.call_id,
            "input_sha256": canonical_hash(params),
        },
        "pro_default",
        run.message,
    )
    assert exported["success"] and exported["row_count"] == 1
    json.dumps(exported)
    run.artifacts = [artifact_from_dict(item) for item in exported["artifacts"]]
    get_agent_run_repository().save(run)
    artifact = run.artifacts[0]
    assert artifact.metadata["owner_user_id"] == str(actor.user_id)
    assert artifact.metadata["tenant_id"] == str(actor.tenant_id)
    response = _client(actor=actor).get(artifact.uri)
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content), read_only=True, data_only=True)
    try:
        assert workbook.sheetnames == ["sales"]
        assert list(workbook.active.values) == [("product_name", "amount"), ("产品甲", 125.5)]
    finally:
        workbook.close()
    assert _client(actor=other).get(artifact.uri).status_code in {403, 404}
    artifact_path(run.run_id, artifact.artifact_id).write_bytes(b"corrupt")
    assert _client(actor=actor).get(artifact.uri).status_code == 410


@pytest.mark.parametrize("registered_template", [False, True])
def test_generated_shipment_download_contains_real_business_cells(
    tmp_path, monkeypatch, registered_template
):
    from io import BytesIO

    from openpyxl import Workbook, load_workbook
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    import app.di.registry as _di_registry
    from app.application.agent_orchestrator.run_models import artifact_from_dict
    from app.db.db_base import Base
    from app.db.models import Product, PurchaseUnit
    from app.domain.shared_services.tools_workflow_shipments_docs import (
        _registered_router_shipment_orders,
    )
    from app.infrastructure.tenant_scope import tenant_scope

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    engine = create_engine(f"sqlite:///{tmp_path / 'shipment.db'}")
    Base.metadata.create_all(engine)
    from app.db.init_db import init_template_tables

    init_template_tables(str(tmp_path / "shipment.db"))
    if registered_template:
        # Registered files must remain within the configured application data root.
        template = tmp_path / "data" / "registered-shipment.xlsx"
        template.parent.mkdir(parents=True, exist_ok=True)
        book = Workbook()
        book.active.title = "发货单"
        book.active["K1"] = "synthetic registered template identity"
        book.active["G3"] = "数量/KG"
        book.save(template)
        book.close()
        with engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO templates (id, template_key, template_name, template_type, "
                    "original_file_path, tenant_id, is_active) "
                    "VALUES (1, 'registered-shipment', 'registered', '发货单', :path, 1, 1)"
                ),
                {"path": str(template)},
            )
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    monkeypatch.setattr("app.db.SessionLocal", factory)
    # Rebuild cached services for this isolated data root.
    monkeypatch.setattr(_di_registry, "_registry", None)
    try:
        with tenant_scope(1):
            with factory() as db:
                db.add(PurchaseUnit(unit_name="下载测试客户"))
                db.add(
                    Product(
                        name="下载测试产品",
                        model_number="9803",
                        price=25,
                        specification="12",
                    )
                )
                db.commit()
            run = AgentRun(user_id="u1", message="生成发货单", status="completed")
            result = _registered_router_shipment_orders(
                "generate",
                {
                    "unit_name": "下载测试客户",
                    **({"template_id": "db:1"} if registered_template else {}),
                    "products": [
                        {"model_number": "9803", "quantity_tins": 3, "tin_spec": 12},
                    ],
                },
                {"run_id": run.run_id},
                "pro_default",
                run.message,
            )
            assert result["success"]
            run.artifacts = [artifact_from_dict(item) for item in result["artifacts"]]
            get_agent_run_repository().save(run)
            response = _client().get(run.artifacts[0].uri)
            assert response.status_code == 200
            workbook = load_workbook(BytesIO(response.content), read_only=True, data_only=True)
            try:
                sheet = workbook["发货单"]
                assert "下载测试客户" in sheet["A2"].value
                data_row = 4 if registered_template else 5
                assert sheet["K1"].value == (
                    "synthetic registered template identity" if registered_template else None
                )
                assert [
                    sheet[f"{column}{data_row}"].value
                    for column in ["A", "D", "E", "F", "G", "H", "I"]
                ] == ["9803", "下载测试产品", 3, 12, 36, 25, 900]
                totals = ["E15", "G15", "D16"] if registered_template else ["E6", "G6", "D7"]
                assert [sheet[cell].value for cell in totals] == [3, 36, 900]
            finally:
                workbook.close()
            assert _client("another-user").get(run.artifacts[0].uri).status_code in {
                403,
                404,
            }
    finally:
        engine.dispose()


def test_create_task_internal_failure_returns_stable_public_message() -> None:
    client = _client()
    with patch(
        "app.fastapi_routes.domains.agent.task_routes.create_unified_task",
        side_effect=RuntimeError("Traceback: database password=do-not-expose"),
    ):
        response = client.post(
            "/api/agent/tasks", json={"task_id": "task-error", "title": "执行任务"}
        )
    assert response.status_code == 503
    assert response.json() == {
        "success": False,
        "message": "Agent 服务暂时不可用，请稍后重试",
    }


def test_workspace_executor_location_is_admin_only(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    admin = _client(is_admin=True).get("/api/agent/task-runtime").json()["data"]
    member = _client(is_admin=False).get("/api/agent/task-runtime").json()["data"]
    assert admin["executor"]["engine"] == "langgraph"
    assert admin["executor"]["workspace_root"] == str(tmp_path)
    assert admin["executor"]["host"]
    assert "executor" not in member


def test_employee_workspace_cannot_spoof_execution_location(monkeypatch, tmp_path):
    from app.fastapi_routes.domains.agent.route_support import (
        authenticated_runtime_context,
    )

    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    result = authenticated_runtime_context(
        {
            "source": "admin_employee_workspace",
            "workspace_root": "/etc",
            "workspace_path": "GitHub",
            "worktree_path": "/private",
            "cwd": "/root",
            "workspace_isolation": "container",
            "user_id": "other",
            "tenant_id": "other",
        },
        AgentPrincipal(user_id="17", tenant_id="7", is_admin=True),
    )
    assert result["workspace_root"] == result["workspace_path"] == str(tmp_path)
    assert result["workspace_isolation"] == "host_workspace"
    assert "worktree_path" not in result and "cwd" not in result
    assert result["user_id"] == "17" and result["tenant_id"] == "7"


def test_enterprise_cannot_claim_admin_employee_workspace():
    from fastapi import HTTPException

    from app.fastapi_routes.domains.agent.route_support import (
        authenticated_runtime_context,
    )

    with pytest.raises(HTTPException) as error:
        authenticated_runtime_context(
            {"source": "admin_employee_workspace"},
            AgentPrincipal(user_id="17", is_admin=False),
        )
    assert error.value.status_code == 403


@pytest.mark.parametrize("tenant_id, expected", [(7, 403), (None, 202)])
def test_workspace_reuses_host_employee_authority_before_enqueue(
    trusted_actor, tenant_id, expected
):
    actor = trusted_actor(role="admin", tier="admin", tenant_id=tenant_id)
    response = _client(actor=actor).post(
        "/api/agent/tasks",
        json={
            "task_id": "workspace-authority",
            "title": "只读自检",
            "tool_id": "employee",
            "action": "execute",
            "params": {"employee_id": "self-checker", "task": "只读自检"},
            "runtime_context": {"source": "admin_employee_workspace"},
        },
    )
    assert response.status_code == expected
    if expected == 403:
        assert response.json()["error_code"] == "employee_host_admin_required"
        assert _client(actor=actor).get("/api/agent/tasks").json()["data"] == []
