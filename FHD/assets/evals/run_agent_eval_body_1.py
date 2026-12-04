from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

FHD_ROOT = Path(__file__).resolve().parents[2]
if str(FHD_ROOT) not in sys.path:
    sys.path.insert(0, str(FHD_ROOT))

DEFAULT_TASKS_PATH = Path(__file__).with_name("agent_tasks.jsonl")

_LLM_ENV_KEYS = (
    "XCAUTO_API_KEY",
    "XCAUTO_PAT",
    "XIUCI_API_KEY",
    "XCAUTO_BASE_URL",
    "XCAUTO_API_BASE",
    "XCAUTO_API_URL",
    "XCAUTO_CHAT_COMPLETIONS_URL",
    "XCAUTO_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_API_URL",
    "DEEPSEEK_MODEL",
    "LLM_PROVIDER",
    "XCAGI_LLM_PROVIDER",
    "LLM_MODEL",
    "DP_MODEL",
)


def load_tasks(path: Path = DEFAULT_TASKS_PATH) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        data = json.loads(stripped)
        if not isinstance(data, dict):
            raise ValueError(f"{path}:{line_number} must be a JSON object")
        data.setdefault("_line_number", line_number)
        tasks.append(data)
    return tasks


def run_eval(path: Path = DEFAULT_TASKS_PATH) -> dict[str, Any]:
    """Run offline fixtures and report their contract and result coverage separately.

    Parent-process mocks cover dispatch, approval and charging. A mocked write
    receipt cannot prove a business effect: those cases keep the original goal
    in business_goal_expected and require the exact unverified terminal state.
    Positive SQL/file/admission cases use real isolated authority stores; the
    score is still a fixture contract score, never process/runtime acceptance.
    """
    from app.application import user_memory_vector_app_service as memory_vector
    from app.application.agent_orchestrator import tool_permission
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.domain.shared_services.kitten_ai_document import pickup
    from app.infrastructure.llm import trace_store
    from app.infrastructure.persistence import user_memory_vector_store as memory_store

    class FixtureToolExecutor(AgentToolExecutor):
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            return self.execute(step, runtime_context=runtime_context)

    with tempfile.TemporaryDirectory(prefix="xcagi-agent-eval-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        isolated_env = {
            "XCAGI_DATA_DIR": str(tmp_path / "xcagi-data"),
            "XCAGI_DESKTOP_DATA_DIR": str(tmp_path / "xcagi-data"),
            "XCAGI_GENAI_TRACE_DIR": str(tmp_path / "xcagi-data" / "logs" / "genai_traces"),
            "DATASET_RAG_STORE_PATH": str(tmp_path / "dataset-rag" / "datasets.json"),
            "DATASET_RAG_VECTOR_INDEX_PATH": str(tmp_path / "dataset-rag" / "vectors.sqlite3"),
            "USER_MEMORY_VECTOR_DB_PATH": str(tmp_path / "user-memory.sqlite3"),
            "ENABLE_SQLITE_VECTOR_FALLBACK": "1",
            "MODEL_USAGE_LEDGER_PATH": str(tmp_path / "model-usage.json"),
            "XCAGI_TOOL_IDEMPOTENCY_PATH": str(tmp_path / "tool-idempotency.sqlite"),
            "KITTEN_PICKUP_DIR": str(tmp_path / "document-pickup"),
        }
        with (
            patch.dict(os.environ, isolated_env, clear=False),
            patch.object(trace_store, "_store", None),
            patch.object(memory_store, "_user_memory_vector_store_instance", None),
            patch.object(memory_store, "_user_memory_sqlite_vector_store_instance", None),
            patch.object(memory_vector, "_user_memory_vector_ingest_service", None),
            patch.object(memory_vector, "_user_memory_rag_service", None),
            patch.object(tool_permission, "_IDEMPOTENCY", {}),
            patch.object(tool_permission, "_LIVE_OWNERS", set()),
            patch.object(pickup, "_CACHED_BASE", None),
            _isolated_task_execution_queue(tmp_path),
            patch(
                "app.application.agent_orchestrator.orchestrator.AgentToolExecutor",
                FixtureToolExecutor,
            ),
            ExitStack() as cleanup,
        ):
            cleanup.callback(trace_store.reset_trace_store)
            results = [run_task(task) for task in load_tasks(path)]
    passed = sum(1 for result in results if result["passed"])
    total = len(results)
    coverage = {
        name: sum(result.get("result_coverage") == name for result in results)
        for name in (
            "business_effect_verified",
            "artifact_integrity_verified",
            "task_admission_verified",
            "read_only_contract",
            "unverified",
            "not_exercised",
        )
    }
    return {
        "suite": "agent_platform_minimum",
        "execution_mode": "fixture_local",
        "tasks_path": str(path),
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "score": round(passed / total, 4) if total else 0.0,
        "coverage": {"fixture_contract_passed": passed, **coverage},
        "results": results,
    }


@contextmanager
def _isolated_task_execution_queue(root: Path):
    """Keep the production approval lookup inside this evaluation's real database."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator import task_execution_repository as queues
    from app.db.models.agent_approval import AgentApprovalConsumption

    engine = create_engine("sqlite:///" + str(root / "task-execution.sqlite"))
    AgentApprovalConsumption.__table__.create(engine)
    try:
        repository = queues.SQLAlchemyTaskExecutionRepository(
            session_factory=sessionmaker(bind=engine)
        )
        with patch.object(queues, "_task_execution_repository", repository):
            yield repository
    finally:
        engine.dispose()


def _fixture_run_repository():
    """Share the real isolated queue database for atomic approval consumption."""
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )

    return SQLAlchemyAgentRunRepository(
        session_factory=get_task_execution_repository()._session_factory
    )


@contextmanager
def _authenticated_route_fixture(client, *, tenant_id=7, role_name="user", permissions=()):
    """Real test-owned host session; never bypass the production principal verifier."""
    from datetime import timedelta
    from uuid import uuid4

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app import db as host_db
    from app.db.bootstrap.orm_tables import _serialized_schema_bind
    from app.db.db_base import Base
    from app.db.models.permission import DEFAULT_PERMISSIONS, Permission, Role
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.domain.shared_services.session_service import SessionService
    from app.infrastructure.tenant_scope import tenant_scope
    from app.utils.security.password_hash import generate_password_hash
    from app.utils.time import utc_now_naive

    with tempfile.TemporaryDirectory(dir=Path.cwd()) as root:
        engine = create_engine("sqlite:///" + str(Path(root) / "fixture-host.sqlite"))
        with _serialized_schema_bind(engine) as schema:
            Base.metadata.create_all(schema)
        factory = sessionmaker(bind=engine)
        sid = uuid4().hex
        with factory.begin() as db:
            role = Role(name=role_name)
            # Route contracts call OCR through the live permission check.
            grants = {p["code"]: p["name"] for p in DEFAULT_PERMISSIONS}
            grants.update({"tool.ocr.request": "请求 OCR"})
            grants.update({code: code for code in permissions})
            role.permissions = [Permission(code=code, name=name) for code, name in grants.items()]
            db.add(role)
            user = User(
                username="fixture-" + sid,
                password=generate_password_hash(uuid4().hex),
                tenant_id=tenant_id,
                role=role_name,
                tier="enterprise",
            )
            db.add(user)
            db.flush()
            user_id = user.id
            db.add(
                UserSession(
                    session_id=sid, user_id=user_id, expires_at=utc_now_naive() + timedelta(hours=1)
                )
            )
        previous = client.headers.get("X-Session-ID")
        client.headers["X-Session-ID"] = sid
        try:
            with (
                tenant_scope(tenant_id),
                patch.object(host_db, "HostSessionLocal", factory),
                patch.object(host_db, "SessionLocal", factory),
                patch("app.db.session.SessionLocal", factory),
                patch("app.application.facades.session_facade.get_session_service", SessionService),
            ):
                yield user_id
        finally:
            if previous is None:
                client.headers.pop("X-Session-ID", None)
            else:
                client.headers["X-Session-ID"] = previous
            engine.dispose()


def run_task(task: dict[str, Any]) -> dict[str, Any]:
    kind = str(task.get("kind") or "")
    if kind == "agent_plan":
        return _run_agent_plan_task(task)
    if kind == "xcauto_credentials":
        return _run_xcauto_credentials_task(task)
    if kind == "llm_trace":
        return _run_llm_trace_task(task)
    if kind == "agent_run_llm_trace":
        return _run_agent_run_llm_trace_task(task)
    if kind == "agent_run_rag_trace":
        return _run_agent_run_rag_trace_task(task)
    if kind == "agent_run_memory_trace":
        return _run_agent_run_memory_trace_task(task)
    if kind == "memory_v2_lifecycle":
        return _run_memory_v2_lifecycle_task(task)
    if kind == "memory_v2_planner_context":
        return _run_memory_v2_planner_context_task(task)
    if kind == "memory_v2_governance":
        return _run_memory_v2_governance_task(task)
    if kind == "agent_run_artifact_trace":
        return _run_agent_run_artifact_trace_task(task)
    if kind == "multimodal_autonomous_plan":
        return _run_multimodal_autonomous_plan_task(task)
    if kind == "excel_vector_route_agent":
        return _run_excel_vector_route_agent_task(task)
    if kind == "ocr_route_agent":
        return _run_ocr_route_agent_task(task)
    if kind == "business_ocr_route_agent":
        return _run_business_ocr_route_agent_task(task)
    if kind == "business_event_route_agent":
        return _run_business_event_route_agent_task(task)
    if kind == "system_maintenance_route_agent":
        return _run_system_maintenance_route_agent_task(task)
    if kind == "dataset_rag_route_agent":
        return _run_dataset_rag_route_agent_task(task)
    if kind == "memory_v2_route_agent":
        return _run_memory_v2_route_agent_task(task)
    if kind == "materials_route_agent":
        return _run_materials_route_agent_task(task)
    if kind == "inventory_route_agent":
        return _run_inventory_route_agent_task(task)
    if kind == "purchase_route_agent":
        return _run_purchase_route_agent_task(task)
    if kind == "finance_route_agent":
        return _run_finance_route_agent_task(task)
    if kind == "products_route_agent":
        return _run_products_route_agent_task(task)
    if kind == "products_compat_route_agent":
        return _run_products_compat_route_agent_task(task)
    if kind == "customers_route_agent":
        return _run_customers_route_agent_task(task)
    if kind == "shipment_records_route_agent":
        return _run_shipment_records_route_agent_task(task)
    if kind == "shipment_orders_route_agent":
        return _run_shipment_orders_route_agent_task(task)
    if kind == "print_route_agent":
        return _run_print_route_agent_task(task)
    if kind == "tools_execute_route_agent":
        return _run_tools_execute_route_agent_task(task)
    if kind == "templates_analyze_route_agent":
        return _run_templates_analyze_route_agent_task(task)
    if kind == "excel_skill_route_agent":
        return _run_excel_skill_route_agent_task(task)
    if kind == "label_template_route_agent":
        return _run_label_template_route_agent_task(task)
    if kind == "document_template_route_agent":
        return _run_document_template_route_agent_task(task)
    if kind == "dataset_rag_document_qa":
        return _run_dataset_rag_document_qa_task(task)
    if kind == "dataset_rag_governance":
        return _run_dataset_rag_governance_task(task)
    if kind == "dataset_rag_version_ops":
        return _run_dataset_rag_version_ops_task(task)
    if kind == "dataset_rag_rbac":
        return _run_dataset_rag_rbac_task(task)
    if kind == "dataset_rag_rebuild_queue":
        return _run_dataset_rag_rebuild_queue_task(task)
    if kind == "dataset_rag_vector_backend":
        return _run_dataset_rag_vector_backend_task(task)
    return _failed(task, f"unknown task kind: {kind}")


def _require_fixture_plan_approval(plan):
    """Use canonical admission policy before persisting a test-owned model plan."""
    from app.application.tools.registered_capabilities import capability_approval_node_ids

    plan.metadata["approval_required_node_ids"] = capability_approval_node_ids(plan)
    return plan


def _review_fixture_run(client, run, repo, checks, expected):
    """Approve the existing run through the live signed-grant HTTP contract."""
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )

    current = client.get(f"/api/agent/runs/{run.run_id}")
    _check_equal(checks, "review_current_run", current.status_code, 200)
    grant = (current.json().get("approval") or {}).get("grant")
    _check_equal(checks, "review_bound_grant_present", bool(grant), True)
    if not grant:
        return run
    response = client.post(f"/api/agent/runs/{run.run_id}/continue", json={"approval_grant": grant})
    _check_equal(checks, "review_enqueued_original_run", response.status_code, 202)
    queue = get_task_execution_repository()
    claim = queue.claim("eval-review-worker", run_id=run.run_id, lease_seconds=30)
    _check_equal(
        checks, "review_original_task_claimed", claim.run_id if claim else None, run.run_id
    )
    if claim is not None:
        AgentTaskDispatcher(execution_repository=queue, run_repository=repo)._execute_claim(
            claim, "eval-review-worker"
        )
    repeated = client.post(f"/api/agent/runs/{run.run_id}/continue", json={"approval_grant": grant})
    _check_equal(checks, "review_grant_cannot_replay", repeated.status_code in {403, 409}, True)
    checks[-1]["http_status"] = repeated.status_code
    return repo.get(run.run_id)


def _review_workspace_fixture_run(client, run, repository, checks, expected):
    """Review the original document plan through the persistent approval workspace."""
    from app import db as host_db
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )
    from app.application.workflow import get_approval_service
    from app.application.workflow.workflow_types import plan_from_dict
    from app.db.models.approval import ApprovalRecord, ApprovalRequest

    plan = plan_from_dict(run.metadata["plan"])
    waiting = next(step for step in run.steps if step.status == "waiting_user")
    node = next(node for node in plan.nodes if node.node_id == waiting.node_id)
    approvals = get_approval_service()
    request = approvals.create_approval_request(
        plan_id=plan.plan_id,
        node=node,
        plan=plan,
        require_persistence=True,
        runtime_context={**run.metadata["runtime_context"], "_approval_agent_run_required": True},
        request_id="eval-" + run.run_id + "-" + waiting.node_id,
    )
    _check_equal(
        checks,
        "workspace_bound_to_original_step",
        approvals.attach_pending_agent_run(
            request.request_id, agent_run_id=run.run_id, approved_step_id=waiting.node_id
        ),
        True,
    )
    with host_db.HostSessionLocal() as db:
        record = db.query(ApprovalRequest).filter_by(request_no=request.request_id).one()
        approval_id = record.id
    response = client.post(
        f"/api/approval/requests/{approval_id}/approve", json={"opinion": "fixture explicit review"}
    )
    _check_equal(
        checks,
        "workspace_review_status",
        response.status_code,
        expected.get("review_status_code", 202),
    )
    _check_equal(
        checks,
        "workspace_original_run",
        ((response.json().get("data") or {}).get("workflow_execution") or {}).get("agent_run_id"),
        run.run_id,
    )
    with host_db.HostSessionLocal() as db:
        _check_equal(
            checks,
            "workspace_review_audit_persisted",
            db.query(ApprovalRecord).filter_by(request_id=approval_id, action="approve").count(),
            1,
        )
    queue = get_task_execution_repository()
    claim = queue.claim("eval-workspace-review", run_id=run.run_id, lease_seconds=30)
    _check_equal(
        checks,
        "workspace_original_task_claimed",
        claim.run_id if claim else None,
        run.run_id if expected.get("review_queued", True) else None,
    )
    if claim is not None:
        AgentTaskDispatcher(execution_repository=queue, run_repository=repository)._execute_claim(
            claim, "eval-workspace-review"
        )
    repeated = client.post(
        f"/api/approval/requests/{approval_id}/approve", json={"opinion": "same review retry"}
    )
    _check_equal(checks, "workspace_review_cannot_replay", repeated.status_code, 400)
    return repository.get(run.run_id)


def _route_contract_client(app, task, repository):
    """Use the original HTTP route before and after explicit durable review."""
    from fastapi.testclient import TestClient

    from app.fastapi_routes.domains.agent.agent_routes import router as agent_router

    app.include_router(agent_router)

    class ReviewedRouteClient(TestClient):
        def __init__(self):
            super().__init__(app, raise_server_exceptions=False)
            self.headers["Idempotency-Key"] = str(task.get("request_id") or task["id"])
            self.fixture_checks = []
            self.fixture_receipts = []

        def request(self, method, url, **kwargs):
            before = {row.run_id for row in repository.list_recent(limit=1000)}
            response = super().request(method, url, **kwargs)
            if str(url).startswith(("/api/approval/", "/api/agent/runs/")):
                return response
            initial = response.json()
            if task["expected"].get("run_attached") is False:
                after = {row.run_id for row in repository.list_recent(limit=1000)}
                _check_equal(
                    self.fixture_checks, "denied_request_admits_no_run", sorted(after - before), []
                )
            receipt = {"method": method, "path": str(url), "initial_response": initial}
            self.fixture_receipts.append(receipt)
            if not initial.get("pending_approval"):
                return response
            checks = self.fixture_checks
            run_id = str(initial.get("run_id") or "")
            run = repository.get(run_id)
            _check_equal(checks, "original_route_waits_for_approval", response.status_code, 202)
            _check_equal(
                checks, "original_route_has_no_effect", len(run.tool_calls) if run else -1, 0
            )
            _check_equal(
                checks, "original_route_owner", run.user_id if run else None, str(self.actor_id)
            )
            from app.application.workflow.approval_persistence import load_durable_workflow_snapshot

            approval_id = str(initial.get("approval_request_id") or "")
            snapshot = load_durable_workflow_snapshot(approval_id, allow_terminal=False)
            _check_equal(
                checks,
                "durable_approval_original_run",
                (snapshot or {}).get("agent_run_id"),
                run_id,
            )
            replay = super().request(method, url, **kwargs)
            _check_equal(checks, "pending_replay_status", replay.status_code, response.status_code)
            for key in ("task_id", "request_id", "run_id", "agent_run_id", "approval_request_id"):
                _check_equal(
                    checks, "pending_replay." + key, replay.json().get(key), initial.get(key)
                )
            if task.get("review_decision") != "approve":
                return response
            reviewed = _review_fixture_run(self, run, repository, checks, task["expected"])
            receipt["reviewed_run_id"] = reviewed.run_id
            receipt["reviewed_run_status"] = reviewed.status
            completed = super().request(method, url, **kwargs)
            receipt["final_response"] = completed.json()
            for key in ("task_id", "request_id", "run_id", "agent_run_id"):
                _check_equal(
                    checks,
                    "reviewed_original_request." + key,
                    completed.json().get(key),
                    initial.get(key),
                )
            return completed

    return ReviewedRouteClient()


@contextmanager
def _route_auth_fixture(client, repository, **kwargs):
    from app.application import agent_orchestrator
    from app.application.agent_orchestrator import run_repository

    kwargs.setdefault("role_name", "admin")
    with (
        _authenticated_route_fixture(client, **kwargs) as actor_id,
        patch.object(agent_orchestrator, "get_agent_run_repository", return_value=repository),
        patch.object(run_repository, "_agent_run_repository", repository),
        patch("app.fastapi_routes.domains.agent.agent_routes.notify_agent_task_dispatcher"),
    ):
        client.actor_id = actor_id
        yield actor_id


def _run_agent_plan_task(task: dict[str, Any]) -> dict[str, Any]:
    if "employee_pack" in task and (
        type(task["employee_pack"]) is not str or task["employee_pack"] != "approval_clerk"
    ):
        raise ValueError("unknown employee pack fixture")
    product_fixture = task.get("product_fixture")
    if "product_fixture" in task and product_fixture != "search_5003":
        raise ValueError("unknown product fixture")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.requests import Request

    from app.application import agent_orchestrator
    from app.application.agent_orchestrator import AgentOrchestrator, run_repository
    from app.application.facades.tools_facade import execute_registered_workflow_tool
    from app.fastapi_routes.approval import router as approval_router
    from app.fastapi_routes.domains.agent.agent_routes import router as agent_router
    from app.fastapi_routes.domains.agent.route_support import authenticated_runtime_context
    from app.infrastructure.auth.agent_principal import require_agent_principal

    checks: list[dict[str, Any]] = []
    expected = dict(task.get("expected") or {})
    dispatches: list[dict[str, Any]] = []
    market_calls: list[dict[str, Any]] = []
    mock_results = [
        dict(item) for item in list(task.get("mock_results") or []) if isinstance(item, dict)
    ]

    def fake_execute(tool_id: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
        dispatch_index = len(dispatches)
        dispatches.append(
            {
                "tool_id": tool_id,
                "action": action,
                "params": _json_safe(params),
            }
        )
        if dispatch_index < len(mock_results):
            return dict(mock_results[dispatch_index])
        if product_fixture and (tool_id, action) == ("business_db", "read"):
            return execute_registered_workflow_tool(tool_id, action, params)
        if (tool_id, action) in {
            ("business_db", "write"),
            ("employee", "execute"),
            ("generate_office_document", "execute"),
        }:
            # Approval/budget fixtures still enter the real executor. Successful
            # business writes must leave the production transaction and receipt
            # in this fixture's isolated SQL store for independent readback.
            return execute_registered_workflow_tool(tool_id, action, params)
        return dict(task.get("mock_result") or {"success": True})

    repo = _fixture_run_repository()
    with tempfile.TemporaryDirectory() as tmp_dir:
        with ExitStack() as stack:
            approval_app = FastAPI()
            approval_app.include_router(agent_router)
            approval_app.include_router(approval_router)
            fixture_client = stack.enter_context(TestClient(approval_app))
            stack.enter_context(
                patch.object(agent_orchestrator, "get_agent_run_repository", return_value=repo)
            )
            stack.enter_context(
                patch(
                    "app.application.agent_orchestrator.orchestrator.get_agent_run_repository",
                    return_value=repo,
                )
            )
            stack.enter_context(_authenticated_route_fixture(fixture_client, role_name="admin"))
            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/api/agent/run",
                    "headers": [(b"x-session-id", fixture_client.headers["X-Session-ID"].encode())],
                }
            )
            principal = require_agent_principal(request, x_user_id=None)
            actor_id = principal.user_id
            if product_fixture:
                from app import db as host_db
                from app.db.models.product import Product

                with host_db.HostSessionLocal.begin() as db:
                    db.add(
                        Product(
                            name="Sample product",
                            model_number="5003",
                            tenant_id=principal.tenant_id,
                        )
                    )
            wallet_backend = str(task.get("wallet_backend") or "audit").strip().lower() or "audit"
            env_patch = {
                "XCAGI_PRODUCT_SKU": "enterprise",
                "WORKSPACE_ROOT": str(Path(tmp_dir) / "workspace"),
                "MODEL_USAGE_LEDGER_PATH": str(Path(tmp_dir) / "model_usage.json"),
                "MODEL_USAGE_WALLET_BACKEND": wallet_backend,
                "MODEL_USAGE_WALLET_REQUIRED": "1" if task.get("wallet_required") else "",
            }
            if "employee_pack" in task:
                # The task selects synthetic fixture data; arbitrary employee
                # configuration must never be copied into the fixture store.
                manifest = {
                    "artifact": "employee_pack",
                    "id": "clerk",
                    "scope": "global",
                    "name": "Fixture quotation clerk",
                    "version": "1.0.0",
                    "employee_config_v2": {
                        "tools": ["sales.quote"],
                        "actions": {"handlers": ["agent"]},
                    },
                }
                mods = Path(tmp_dir) / "mods"
                pack = mods / "_employees" / manifest["id"]
                pack.mkdir(parents=True)
                (pack / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                env_patch["XCAGI_MODS_ROOT"] = str(mods)
            if wallet_backend == "market":
                env_patch.update(
                    {
                        "MODEL_USAGE_MARKET_BASE_URL": str(
                            task.get("market_base_url") or "http://market.eval"
                        ),
                        "MODEL_USAGE_MARKET_AUTH_TOKEN": str(
                            task.get("market_auth_token") or "eval-market-token"
                        ),
                        "MODEL_USAGE_MARKET_YUAN_PER_COST_UNIT": str(
                            task.get("market_yuan_per_cost_unit") or "0.02"
                        ),
                    }
                )
            stack.enter_context(patch.dict(os.environ, env_patch, clear=False))
            Path(env_patch["WORKSPACE_ROOT"]).mkdir()
            if any(
                node.get("tool_id") == "generate_office_document"
                for node in (task.get("plan") or {}).get("nodes", [])
            ):
                import io

                from docx import Document

                document = Document()
                document.add_paragraph("Approved fixture contract for Acme Trading.")
                content = io.BytesIO()
                document.save(content)
                stack.enter_context(
                    patch(
                        "app.domain.shared_services.kitten_ai_document.generate.generate_office_file",
                        return_value=(content.getvalue(), "contract.docx"),
                    )
                )
            if "wallet_balance_units" in task:
                from app.infrastructure.billing.model_usage import set_model_wallet_balance

                set_model_wallet_balance(
                    actor_id,
                    int(task.get("wallet_balance_units") or 0),
                    reason="agent_eval",
                )
            if wallet_backend == "market":
                from app.infrastructure.billing import model_usage

                responses = _market_wallet_eval_responses(task)
                stack.enter_context(
                    patch.object(
                        model_usage.httpx,
                        "Client",
                        lambda *args, **kwargs: _EvalMarketWalletClient(responses, market_calls),
                    )
                )
            stack.enter_context(
                patch(
                    "app.application.facades.tools_facade.execute_registered_workflow_tool",
                    side_effect=fake_execute,
                )
            )
            stack.enter_context(patch.object(run_repository, "_agent_run_repository", repo))
            stack.enter_context(
                patch("app.fastapi_routes.domains.agent.agent_routes.notify_agent_task_dispatcher")
            )
            orchestrator = AgentOrchestrator(repository=repo)
            run = orchestrator.start_run_from_plan(
                user_id=actor_id,
                message=str(task.get("message") or task.get("id") or ""),
                plan=_require_fixture_plan_approval(_build_plan(task)),
                runtime_context=authenticated_runtime_context(
                    {"source": "agent_eval", "task_id": str(task.get("id") or "")}, principal
                ),
            )
            initial_status = run.status
            dispatch_before_approval = len(dispatches)

            if expected.get("continue_after_approval"):
                review = (
                    _review_workspace_fixture_run
                    if task.get("review_channel") == "workspace"
                    else _review_fixture_run
                )
                run = review(fixture_client, run, repo, checks, expected)

    _check_equal(
        checks,
        "initial_status",
        initial_status,
        expected.get("initial_status"),
        skip_when_expected_missing=True,
    )
    _check_equal(checks, "final_status", run.status, expected.get("final_status"))
    if expected.get("run_error_contains"):
        _check_equal(
            checks, "run_error_contains", str(expected["run_error_contains"]) in run.error, True
        )
    _check_equal(
        checks,
        "dispatch_before_approval",
        dispatch_before_approval,
        expected.get("dispatch_before_approval"),
        skip_when_expected_missing=True,
    )
    _check_equal(checks, "dispatch_count", len(dispatches), expected.get("dispatch_count"))
    _check_equal(checks, "tool_call_count", len(run.tool_calls), expected.get("tool_call_count"))
    _check_equal(
        checks,
        "artifact_count",
        len(run.artifacts),
        expected.get("artifact_count"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "repair_count",
        run.metadata.get("repair_count"),
        expected.get("repair_count"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "observation_count",
        run.metadata.get("observation_count"),
        expected.get("observation_count"),
        skip_when_expected_missing=True,
    )
    for key in (
        "ai_cost_budget_units",
        "ai_cost_budget_remaining_units",
        "ai_cost_budget_exceeded",
        "ai_cost_units_total",
        "llm_call_count",
        "llm_token_total",
        "llm_cost_units_total",
        "model_usage_entry_count",
        "model_usage_cost_units_total",
        "model_usage_ledger_status",
        "tool_usage_entry_count",
        "tool_usage_cost_units_total",
        "tool_usage_ledger_status",
        "tool_usage_refund_count",
        "tool_usage_refund_cost_units_total",
        "tool_usage_refund_status",
        "model_wallet_balance_units",
        "ai_wallet_balance_units",
        "model_wallet_balance_yuan",
        "ai_wallet_balance_yuan",
    ):
        _check_equal(
            checks,
            key,
            run.metadata.get(key),
            expected.get(key),
            skip_when_expected_missing=True,
        )
    _check_equal(
        checks,
        "market_wallet_call_count",
        len(market_calls),
        expected.get("market_wallet_call_count"),
        skip_when_expected_missing=True,
    )
    if len(market_calls) >= 3 and "market_wallet_refund_amount_yuan" in expected:
        _check_equal(
            checks,
            "market_wallet.calls[2].json.refund_amount",
            (market_calls[2].get("json") or {}).get("refund_amount"),
            expected.get("market_wallet_refund_amount_yuan"),
        )
    if run.llm_calls:
        call = run.llm_calls[0]
        for key in ("provider_id", "provider", "model", "billing_status", "billing_source"):
            expected_key = f"llm_{key}"
            if expected_key in expected:
                _check_equal(
                    checks,
                    f"llm_calls[0].{key}",
                    getattr(call, key),
                    expected.get(expected_key),
                )
    _check_tool_calls(checks, run.tool_calls, list(expected.get("tool_calls") or []))
    _check_step_attempts(checks, run.steps, list(expected.get("step_attempt_counts") or []))
    _check_final_step_params(checks, run.steps, dict(expected.get("final_step_params") or {}))
    _check_final_node_outputs(
        checks, run.final_output, dict(expected.get("final_node_outputs") or {})
    )
    if run.artifacts and "artifact_type" in expected:
        _check_equal(
            checks,
            "artifacts[0].artifact_type",
            run.artifacts[0].artifact_type,
            expected.get("artifact_type"),
        )
    _check_event_types(checks, run.events, list(expected.get("event_types") or []))
    _check_step_errors(checks, run.steps, list(expected.get("step_errors") or []))
    return _result(
        task,
        checks,
        {"run": run.to_dict(), "dispatches": dispatches, "market_calls": market_calls},
    )


def _run_xcauto_credentials_task(task: dict[str, Any]) -> dict[str, Any]:
    expected = dict(task.get("expected") or {})
    checks: list[dict[str, Any]] = []
    with _patched_llm_env(dict(task.get("env") or {})):
        from app.infrastructure.llm.providers.credentials import (
            resolve_default_chat_model,
            resolve_default_openai_provider,
            resolve_openai_env_credentials,
            resolve_xcauto_credentials,
        )

        creds = resolve_xcauto_credentials()
        api_key, base_url = resolve_openai_env_credentials()
        actual = {
            "provider": resolve_default_openai_provider(),
            "model": resolve_default_chat_model(),
            "api_key": creds.api_key if creds else "",
            "api_url": creds.api_url if creds else "",
            "openai_api_key": api_key,
            "openai_base_url": base_url,
            "active_provider": _resolve_active_provider_id(),
        }

    for key, expected_value in expected.items():
        _check_equal(checks, key, actual.get(key), expected_value)
    return _result(task, checks, {"actual": actual})


def _resolve_active_provider_id() -> str:
    registry = None
    try:
        import app.infrastructure.llm.providers.registry as registry

        registry._registry = None
        provider = registry.get_active_provider()
        return str(getattr(provider, "provider_id", "") or "") if provider is not None else ""
    finally:
        if registry is not None:
            registry._registry = None


def _run_llm_trace_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.agent_runtime.pipeline import completion_usage, meter_llm_call
    from app.infrastructure.billing.model_usage import list_model_usage_entries

    # This fixture exercises the live runtime metering seam and its durable
    # readback. It never constructs the retired conversation model executor.
    with (
        tempfile.TemporaryDirectory() as root,
        patch.dict(
            os.environ,
            {
                "MODEL_USAGE_LEDGER_PATH": str(Path(root) / "model-usage.json"),
                "MODEL_USAGE_WALLET_BACKEND": "audit",
                "MODEL_USAGE_WALLET_REQUIRED": "",
            },
        ),
    ):
        trace = (
            meter_llm_call(
                source="agent_eval",
                run_id=str(task["id"]),
                user_id="eval-user",
                provider_id="openai_compatible",
                provider="xcauto",
                model="xcauto-account",
                usage=completion_usage(
                    {"usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}}
                ),
            )
            or {}
        )
        entries = list_model_usage_entries(run_id=str(task["id"]), limit=10)
    checks: list[dict[str, Any]] = []
    for key, expected_value in dict(task.get("expected") or {}).items():
        _check_equal(checks, key, trace.get(key), expected_value)
    _check_equal(checks, "persisted_count", len(entries), 1)
    _check_equal(checks, "persisted_trace", entries[0] if entries else None, trace)
    _check_equal(checks, "run_id", trace.get("run_id"), task["id"])
    return _result(task, checks, {"trace": trace, "entries": entries})


class _EvalMarketWalletResponse:
    def __init__(self, status_code: int, body: dict[str, Any]) -> None:
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body, ensure_ascii=False, default=str)

    def json(self) -> dict[str, Any]:
        return self._body


class _EvalMarketWalletClient:
    def __init__(
        self, responses: list[_EvalMarketWalletResponse], calls: list[dict[str, Any]]
    ) -> None:
        self._responses = responses
        self._calls = calls

    def __enter__(self) -> _EvalMarketWalletClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def post(
        self,
        url: str,
        *,
        headers: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> _EvalMarketWalletResponse:
        self._calls.append({"url": url, "headers": headers or {}, "json": json or {}})
        if not self._responses:
            return _EvalMarketWalletResponse(500, {"ok": False, "message": "missing eval response"})
        return self._responses.pop(0)


def _market_wallet_eval_responses(task: dict[str, Any]) -> list[_EvalMarketWalletResponse]:
    configured = task.get("market_wallet_responses")
    if isinstance(configured, list) and configured:
        return [
            _EvalMarketWalletResponse(
                int(row.get("status_code") or 200),
                dict(row.get("body") or {}),
            )
            for row in configured
            if isinstance(row, dict)
        ]
    return [
        _EvalMarketWalletResponse(
            200,
            {
                "ok": True,
                "hold": {"hold_no": "AIH-EVAL", "amount": "0.02", "status": "held"},
                "balance": "9.98",
            },
        ),
        _EvalMarketWalletResponse(
            200,
            {
                "ok": True,
                "hold": {
                    "hold_no": "AIH-EVAL",
                    "amount": "0.02",
                    "settled_amount": "0.02",
                    "status": "settled",
                },
                "balance": "9.98",
            },
        ),
    ]


def _minimal_pdf_bytes(text: str) -> bytes:
    safe = (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
        .replace("\n", " ")
    )
    stream = f"BT\n/F1 18 Tf\n72 720 Td\n({safe}) Tj\nET\n".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"endstream",
    ]
    pdf = b"%PDF-1.4\n"
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n"
    xref_offset = len(pdf)
    pdf += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    pdf += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        pdf += f"{offset:010d} 00000 n \n".encode("ascii")
    pdf += (
        b"trailer\n"
        + f"<< /Root 1 0 R /Size {len(objects) + 1} >>\n".encode("ascii")
        + f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return pdf


def _run_dataset_rag_document_qa_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.dataset_rag_app_service import DatasetRagApplicationService

    expected = dict(task.get("expected") or {})
    checks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        storage_path = tmp_path / "dataset_store.json"
        service = DatasetRagApplicationService(
            embedder=None,
            allowed_roots=[tmp_path],
            storage_path=storage_path,
        )
        document_text = str(task.get("document_text") or "")
        source = str(task.get("source") or "document.txt")
        if str(task.get("file_kind") or "").lower() == "pdf":
            file_path = tmp_path / source
            file_path.write_bytes(_minimal_pdf_bytes(document_text))
            ingest_result = service.ingest_document(
                dataset_id=str(task.get("dataset_id") or "eval"),
                file_path=str(file_path),
                source=source,
                chunk_strategy=str(task.get("chunk_strategy") or "fixed"),
                chunk_size=int(task.get("chunk_size") or 500),
                chunk_overlap=int(task.get("chunk_overlap") or 50),
            )
        else:
            ingest_result = service.ingest_document(
                dataset_id=str(task.get("dataset_id") or "eval"),
                text=document_text,
                source=source,
                chunk_strategy=str(task.get("chunk_strategy") or "fixed"),
                chunk_size=int(task.get("chunk_size") or 500),
                chunk_overlap=int(task.get("chunk_overlap") or 50),
            )
        answer_result = service.answer(
            dataset_id=str(task.get("dataset_id") or "eval"),
            query=str(task.get("query") or ""),
            top_k=int(task.get("top_k") or 5),
        )
        status_result = service.status(str(task.get("dataset_id") or "eval"))
        reloaded_service = DatasetRagApplicationService(
            embedder=None,
            allowed_roots=[tmp_path],
            storage_path=storage_path,
        )
        reload_answer_result = reloaded_service.answer(
            dataset_id=str(task.get("dataset_id") or "eval"),
            query=str(task.get("query") or ""),
            top_k=int(task.get("top_k") or 5),
        )
        reload_status_result = reloaded_service.status(str(task.get("dataset_id") or "eval"))

    _check_equal(checks, "ingest.success", ingest_result.get("success"), True)
    document = (
        ingest_result.get("document") if isinstance(ingest_result.get("document"), dict) else {}
    )
    _check_equal(
        checks,
        "document.parser",
        document.get("parser"),
        expected.get("parser"),
        skip_when_expected_missing=True,
    )
    if "chunk_count_min" in expected:
        actual_count = int(ingest_result.get("chunk_count") or 0)
        checks.append(
            {
                "name": "chunk_count_min",
                "passed": actual_count >= int(expected.get("chunk_count_min") or 0),
                "actual": actual_count,
                "expected": expected.get("chunk_count_min"),
            }
        )
    _check_equal(checks, "answer.success", answer_result.get("success"), True)
    if "answer_contains" in expected:
        checks.append(
            {
                "name": "answer_contains",
                "passed": str(expected.get("answer_contains") or "")
                in str(answer_result.get("answer") or ""),
                "actual": answer_result.get("answer"),
                "expected": expected.get("answer_contains"),
            }
        )
    citations = (
        answer_result.get("citations") if isinstance(answer_result.get("citations"), list) else []
    )
    if "citation_count_min" in expected:
        checks.append(
            {
                "name": "citation_count_min",
                "passed": len(citations) >= int(expected.get("citation_count_min") or 0),
                "actual": len(citations),
                "expected": expected.get("citation_count_min"),
            }
        )
    if citations and "first_citation_source_contains" in expected:
        source_url = str(citations[0].get("source_url") or "")
        checks.append(
            {
                "name": "citations[0].source_url_contains",
                "passed": str(expected.get("first_citation_source_contains") or "") in source_url,
                "actual": source_url,
                "expected": expected.get("first_citation_source_contains"),
            }
        )
    _check_equal(
        checks,
        "status.document_count",
        status_result.get("document_count"),
        expected.get("document_count"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "reload.status.document_count",
        reload_status_result.get("document_count"),
        expected.get("reload_document_count"),
        skip_when_expected_missing=True,
    )
    if "reload_answer_contains" in expected:
        checks.append(
            {
                "name": "reload_answer_contains",
                "passed": str(expected.get("reload_answer_contains") or "")
                in str(reload_answer_result.get("answer") or ""),
                "actual": reload_answer_result.get("answer"),
                "expected": expected.get("reload_answer_contains"),
            }
        )
    reload_citations = (
        reload_answer_result.get("citations")
        if isinstance(reload_answer_result.get("citations"), list)
        else []
    )
    if "reload_citation_count_min" in expected:
        checks.append(
            {
                "name": "reload_citation_count_min",
                "passed": len(reload_citations)
                >= int(expected.get("reload_citation_count_min") or 0),
                "actual": len(reload_citations),
                "expected": expected.get("reload_citation_count_min"),
            }
        )
    return _result(
        task,
        checks,
        {
            "ingest": ingest_result,
            "answer": answer_result,
            "status": status_result,
            "reload_answer": reload_answer_result,
            "reload_status": reload_status_result,
        },
    )


def _run_dataset_rag_governance_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.dataset_rag_app_service import DatasetRagApplicationService

    def embedder(text: str) -> list[float]:
        lowered = text.lower()
        return [
            float(lowered.count("xcauto")),
            float(lowered.count("deepseek")),
            float(len(lowered.split())),
        ]

    expected = dict(task.get("expected") or {})
    checks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        storage_path = tmp_path / "dataset_store.json"
        service = DatasetRagApplicationService(
            embedder=embedder,
            allowed_roots=[tmp_path],
            storage_path=storage_path,
        )
        ingests: list[dict[str, Any]] = []
        for document in list(task.get("documents") or []):
            if not isinstance(document, dict):
                continue
            ingests.append(
                service.ingest_document(
                    dataset_id=str(task.get("dataset_id") or "eval-governed"),
                    tenant_id=str(document.get("tenant_id") or ""),
                    version=str(document.get("version") or ""),
                    source=str(document.get("source") or "document.md"),
                    text=str(document.get("text") or ""),
                    chunk_strategy=str(document.get("chunk_strategy") or "fixed"),
                    metadata=dict(document.get("metadata") or {}),
                )
            )
        latest_answer = service.answer(
            dataset_id=str(task.get("dataset_id") or "eval-governed"),
            tenant_id=str(task.get("tenant_id") or ""),
            version=str(task.get("version") or "latest"),
            metadata_filter=dict(task.get("metadata_filter") or {}),
            rerank=bool(task.get("rerank", True)),
            query=str(task.get("query") or ""),
            top_k=int(task.get("top_k") or 1),
        )
        status = service.status(str(task.get("dataset_id") or "eval-governed"))
        reloaded = DatasetRagApplicationService(
            embedder=embedder,
            allowed_roots=[tmp_path],
            storage_path=storage_path,
        )
        reload_answer = reloaded.answer(
            dataset_id=str(task.get("dataset_id") or "eval-governed"),
            tenant_id=str(task.get("tenant_id") or ""),
            version=str(task.get("version") or "latest"),
            metadata_filter=dict(task.get("metadata_filter") or {}),
            rerank=bool(task.get("rerank", True)),
            query=str(task.get("query") or ""),
            top_k=int(task.get("top_k") or 1),
        )
        reload_status = reloaded.status(str(task.get("dataset_id") or "eval-governed"))

    _check_equal(checks, "ingest_count", len(ingests), expected.get("ingest_count"))
    _check_equal(checks, "all_ingests_success", all(item.get("success") for item in ingests), True)
    if "latest_answer_contains" in expected:
        checks.append(
            {
                "name": "latest_answer_contains",
                "passed": str(expected.get("latest_answer_contains") or "")
                in str(latest_answer.get("answer") or ""),
                "actual": latest_answer.get("answer"),
                "expected": expected.get("latest_answer_contains"),
            }
        )
    if "latest_answer_not_contains" in expected:
        checks.append(
            {
                "name": "latest_answer_not_contains",
                "passed": str(expected.get("latest_answer_not_contains") or "")
                not in str(latest_answer.get("answer") or ""),
                "actual": latest_answer.get("answer"),
                "expected": expected.get("latest_answer_not_contains"),
            }
        )
    chunks = latest_answer.get("chunks") if isinstance(latest_answer.get("chunks"), list) else []
    first_metadata = (
        chunks[0].get("metadata")
        if chunks and isinstance(chunks[0], dict) and isinstance(chunks[0].get("metadata"), dict)
        else {}
    )
    _check_equal(
        checks,
        "chunks[0].metadata.tenant_id",
        first_metadata.get("tenant_id"),
        expected.get("tenant_id"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "chunks[0].metadata.document_version",
        first_metadata.get("document_version"),
        expected.get("document_version"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "chunks[0].metadata.private_embedding_absent",
        "_embedding" not in first_metadata,
        True,
    )
    index = status.get("index") if isinstance(status.get("index"), dict) else {}
    reload_index = (
        reload_status.get("index") if isinstance(reload_status.get("index"), dict) else {}
    )
    _check_equal(
        checks,
        "status.index.embedding_persisted",
        index.get("embedding_persisted"),
        expected.get("embedding_persisted"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "reload.index.embedding_count",
        reload_index.get("embedding_count"),
        index.get("embedding_count"),
    )
    if "reload_answer_contains" in expected:
        checks.append(
            {
                "name": "reload_answer_contains",
                "passed": str(expected.get("reload_answer_contains") or "")
                in str(reload_answer.get("answer") or ""),
                "actual": reload_answer.get("answer"),
                "expected": expected.get("reload_answer_contains"),
            }
        )
    return _result(
        task,
        checks,
        {
            "ingests": ingests,
            "answer": latest_answer,
            "status": status,
            "reload_answer": reload_answer,
            "reload_status": reload_status,
        },
    )


def _run_dataset_rag_version_ops_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.dataset_rag_app_service import DatasetRagApplicationService

    def embedder(text: str) -> list[float]:
        lowered = text.lower()
        return [
            float(len(lowered)),
            float(lowered.count("xcauto")),
            float(lowered.count("local")),
        ]

    expected = dict(task.get("expected") or {})
    checks: list[dict[str, Any]] = []
    dataset_id = str(task.get("dataset_id") or "versioned-eval")
    source = str(task.get("source") or "policy.md")
    tenant_id = str(task.get("tenant_id") or "tenant-a")
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        storage_path = tmp_path / "dataset_store.json"
        service = DatasetRagApplicationService(
            embedder=embedder,
            allowed_roots=[tmp_path],
            storage_path=storage_path,
        )
        ingests: list[dict[str, Any]] = []
        for document in list(task.get("documents") or []):
            if not isinstance(document, dict):
                continue
            ingests.append(
                service.ingest_document(
                    dataset_id=dataset_id,
                    tenant_id=tenant_id,
                    source=source,
                    text=str(document.get("text") or ""),
                    chunk_strategy=str(document.get("chunk_strategy") or "fixed"),
                    metadata=dict(document.get("metadata") or {}),
                )
            )
        diff = service.diff_versions(
            dataset_id=dataset_id,
            tenant_id=tenant_id,
            source=source,
            from_version=str(task.get("from_version") or "1"),
            to_version=str(task.get("to_version") or "latest"),
        )
        rollback = service.rollback_document_version(
            dataset_id=dataset_id,
            tenant_id=tenant_id,
            source=source,
            target_version=str(task.get("rollback_target_version") or "1"),
            metadata=dict(task.get("rollback_metadata") or {}),
        )
        latest_answer = service.answer(
            dataset_id=dataset_id,
            tenant_id=tenant_id,
            version="latest",
            query=str(task.get("query") or ""),
            top_k=int(task.get("top_k") or 1),
        )
        rebuild = service.start_rebuild_index(
            dataset_id=dataset_id,
            tenant_id=tenant_id,
            metadata_filter=dict(task.get("metadata_filter") or {}),
            background=False,
        )
        job_id = str((rebuild.get("job") or {}).get("job_id") or "")
        job_status = service.get_rebuild_job(dataset_id, job_id)
        status = service.status(dataset_id)
        reloaded = DatasetRagApplicationService(
            embedder=embedder,
            allowed_roots=[tmp_path],
            storage_path=storage_path,
        )
        reload_status = reloaded.status(dataset_id)
        reload_job_status = reloaded.get_rebuild_job(dataset_id, job_id)

    _check_equal(checks, "ingest_count", len(ingests), expected.get("ingest_count"))
    _check_equal(checks, "all_ingests_success", all(item.get("success") for item in ingests), True)
    _check_equal(checks, "diff.success", diff.get("success"), True)
    _check_equal(checks, "diff.changed", diff.get("changed"), expected.get("diff_changed"))
    if "diff_added_contains" in expected:
        added = "\n".join(str(line) for line in diff.get("added_lines") or [])
        checks.append(
            {
                "name": "diff_added_contains",
                "passed": str(expected.get("diff_added_contains") or "") in added,
                "actual": added,
                "expected": expected.get("diff_added_contains"),
            }
        )
    if "diff_removed_contains" in expected:
        removed = "\n".join(str(line) for line in diff.get("removed_lines") or [])
        checks.append(
            {
                "name": "diff_removed_contains",
                "passed": str(expected.get("diff_removed_contains") or "") in removed,
                "actual": removed,
                "expected": expected.get("diff_removed_contains"),
            }
        )
    _check_equal(checks, "rollback.success", rollback.get("success"), True)
    rollback_doc = rollback.get("document") if isinstance(rollback.get("document"), dict) else {}
    _check_equal(
        checks,
        "rollback.document.version",
        rollback_doc.get("version"),
        expected.get("rollback_version"),
    )
    rollback_metadata = (
        rollback_doc.get("metadata") if isinstance(rollback_doc.get("metadata"), dict) else {}
    )
    _check_equal(
        checks,
        "rollback.metadata.rollback_from_version",
        rollback_metadata.get("rollback_from_version"),
        expected.get("rollback_from_version"),
        skip_when_expected_missing=True,
    )
    if "latest_after_rollback_contains" in expected:
        checks.append(
            {
                "name": "latest_after_rollback_contains",
                "passed": str(expected.get("latest_after_rollback_contains") or "")
                in str(latest_answer.get("answer") or ""),
                "actual": latest_answer.get("answer"),
                "expected": expected.get("latest_after_rollback_contains"),
            }
        )
    _check_equal(checks, "rebuild.success", rebuild.get("success"), True)
    _check_equal(
        checks,
        "rebuild.job.status",
        (rebuild.get("job") or {}).get("status"),
        expected.get("rebuild_status"),
    )
    _check_equal(
        checks,
        "job_status.job.status",
        (job_status.get("job") or {}).get("status"),
        expected.get("rebuild_status"),
    )
    _check_equal(
        checks,
        "status.rebuild_job_count",
        status.get("rebuild_job_count"),
        expected.get("rebuild_job_count"),
    )
    _check_equal(
        checks,
        "reload_status.document_count",
        reload_status.get("document_count"),
        expected.get("reload_document_count"),
    )
    _check_equal(
        checks,
        "reload_job_status.job.status",
        (reload_job_status.get("job") or {}).get("status"),
        expected.get("rebuild_status"),
    )
    return _result(
        task,
        checks,
        {
            "ingests": ingests,
            "diff": diff,
            "rollback": rollback,
            "latest_answer": latest_answer,
            "rebuild": rebuild,
            "job_status": job_status,
            "status": status,
            "reload_status": reload_status,
            "reload_job_status": reload_job_status,
        },
    )


def _run_dataset_rag_rbac_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.dataset_rag_app_service import (
        DatasetAccessContext,
        DatasetRagApplicationService,
    )

    expected = dict(task.get("expected") or {})
    checks: list[dict[str, Any]] = []
    dataset_id = str(task.get("dataset_id") or "secure-eval")
    admin = DatasetAccessContext(
        actor_id="admin",
        permissions=frozenset({"dataset.admin"}),
        is_admin=True,
    )
    tenant_id = str(task.get("tenant_id") or "tenant-a")
    other_tenant_id = str(task.get("other_tenant_id") or "tenant-b")
    tenant_reader = DatasetAccessContext(
        actor_id="tenant-reader",
        tenant_id=tenant_id,
        permissions=frozenset({"dataset.read"}),
    )
    tenant_writer = DatasetAccessContext(
        actor_id="tenant-writer",
        tenant_id=tenant_id,
        permissions=frozenset({"dataset.read", "dataset.write"}),
    )
    other_reader = DatasetAccessContext(
        actor_id="other-reader",
        tenant_id=other_tenant_id,
        permissions=frozenset({"dataset.read"}),
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        service = DatasetRagApplicationService(
            embedder=None,
            allowed_roots=[tmp_path],
            storage_path=tmp_path / "dataset_store.json",
        )
        own_ingest = service.ingest_document(
            dataset_id=dataset_id,
            tenant_id=tenant_id,
            source=str(task.get("source") or "policy.md"),
            text=str(task.get("own_text") or "Tenant A policy uses XCauto."),
            chunk_strategy="fixed",
            access_context=admin,
        )
        other_ingest = service.ingest_document(
            dataset_id=dataset_id,
            tenant_id=other_tenant_id,
            source=str(task.get("source") or "policy.md"),
            text=str(task.get("other_text") or "Tenant B policy mentions DeepSeek."),
            chunk_strategy="fixed",
            access_context=admin,
        )
        own_answer = service.answer(
            dataset_id=dataset_id,
            query=str(task.get("query") or "Which model is in my policy?"),
            top_k=2,
            access_context=tenant_reader,
        )
        cross_answer = service.answer(
            dataset_id=dataset_id,
            tenant_id=other_tenant_id,
            query=str(task.get("cross_query") or "Which model is in tenant B policy?"),
            access_context=tenant_reader,
        )
        write_denied = service.ingest_document(
            dataset_id=dataset_id,
            source="denied.md",
            text="read-only users cannot write",
            access_context=tenant_reader,
        )
        implicit_tenant_write = service.ingest_document(
            dataset_id=dataset_id,
            source="writer.md",
            text=str(task.get("writer_text") or "Tenant A writer can append a policy."),
            chunk_strategy="fixed",
            access_context=tenant_writer,
        )
        scoped_status = service.status(dataset_id, access_context=tenant_reader)
        admin_status = service.status(dataset_id, access_context=admin)
        cross_delete = service.delete_document(
            dataset_id,
            str((other_ingest.get("document") or {}).get("document_id") or ""),
            access_context=tenant_writer,
        )
        rebuild = service.start_rebuild_index(
            dataset_id=dataset_id,
            background=False,
            access_context=tenant_writer,
        )
        job_id = str((rebuild.get("job") or {}).get("job_id") or "")
        cross_job = service.get_rebuild_job(dataset_id, job_id, access_context=other_reader)
        reloaded = DatasetRagApplicationService(
            embedder=None,
            allowed_roots=[tmp_path],
            storage_path=tmp_path / "dataset_store.json",
        )
        reload_scoped_status = reloaded.status(dataset_id, access_context=tenant_reader)

    _check_equal(checks, "own_ingest.success", own_ingest.get("success"), True)
    _check_equal(checks, "other_ingest.success", other_ingest.get("success"), True)
    _check_equal(checks, "own_answer.success", own_answer.get("success"), True)
    if "own_answer_contains" in expected:
        checks.append(
            {
                "name": "own_answer_contains",
                "passed": str(expected.get("own_answer_contains") or "")
                in str(own_answer.get("answer") or ""),
                "actual": own_answer.get("answer"),
                "expected": expected.get("own_answer_contains"),
            }
        )
    if "own_answer_not_contains" in expected:
        checks.append(
            {
                "name": "own_answer_not_contains",
                "passed": str(expected.get("own_answer_not_contains") or "")
                not in str(own_answer.get("answer") or ""),
                "actual": own_answer.get("answer"),
                "expected": expected.get("own_answer_not_contains"),
            }
        )
    _check_equal(
        checks,
        "cross_answer.error_code",
        cross_answer.get("error_code"),
        expected.get("permission_error_code"),
    )
    _check_equal(
        checks,
        "write_denied.required_permission",
        write_denied.get("required_permission"),
        expected.get("write_permission"),
    )
    _check_equal(
        checks,
        "implicit_tenant_write.document.tenant_id",
        (implicit_tenant_write.get("document") or {}).get("tenant_id"),
        tenant_id,
    )
    _check_equal(
        checks,
        "scoped_status.document_count",
        scoped_status.get("document_count"),
        expected.get("scoped_document_count"),
    )
    _check_equal(
        checks,
        "scoped_status.tenant_ids",
        scoped_status.get("tenant_ids"),
        expected.get("scoped_tenant_ids"),
    )
    _check_equal(
        checks,
        "admin_status.document_count",
        admin_status.get("document_count"),
        expected.get("admin_document_count"),
    )
    _check_equal(
        checks,
        "cross_delete.error_code",
        cross_delete.get("error_code"),
        expected.get("permission_error_code"),
    )
    _check_equal(checks, "rebuild.success", rebuild.get("success"), True)
    _check_equal(
        checks,
        "rebuild.job.tenant_id",
        (rebuild.get("job") or {}).get("tenant_id"),
        tenant_id,
    )
    _check_equal(
        checks,
        "cross_job.error_code",
        cross_job.get("error_code"),
        expected.get("permission_error_code"),
    )
    _check_equal(
        checks,
        "reload_scoped_status.document_count",
        reload_scoped_status.get("document_count"),
        expected.get("scoped_document_count"),
    )
    return _result(
        task,
        checks,
        {
            "own_ingest": own_ingest,
            "other_ingest": other_ingest,
            "own_answer": own_answer,
            "cross_answer": cross_answer,
            "write_denied": write_denied,
            "implicit_tenant_write": implicit_tenant_write,
            "scoped_status": scoped_status,
            "admin_status": admin_status,
            "cross_delete": cross_delete,
            "rebuild": rebuild,
            "cross_job": cross_job,
            "reload_scoped_status": reload_scoped_status,
        },
    )


def _run_dataset_rag_rebuild_queue_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.dataset_rag_app_service import (
        DatasetAccessContext,
        DatasetRagApplicationService,
    )

    expected = dict(task.get("expected") or {})
    checks: list[dict[str, Any]] = []
    dataset_id = str(task.get("dataset_id") or "queue-eval")
    tenant_id = str(task.get("tenant_id") or "tenant-a")
    writer = DatasetAccessContext(
        actor_id="queue-writer",
        tenant_id=tenant_id,
        permissions=frozenset({"dataset.read", "dataset.write"}),
    )
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        storage_path = tmp_path / "dataset_store.json"
        service = DatasetRagApplicationService(
            embedder=lambda text: [float(len(text)), float(text.lower().count("xcauto"))],
            allowed_roots=[tmp_path],
            storage_path=storage_path,
            max_concurrent_rebuild_jobs=int(task.get("max_concurrent_rebuild_jobs") or 1),
            rebuild_workers_enabled=False,
        )
        ingest = service.ingest_document(
            dataset_id=dataset_id,
            source=str(task.get("source") or "policy.md"),
            text=str(task.get("document_text") or "Tenant A queue policy uses XCauto."),
            chunk_strategy="fixed",
            access_context=writer,
        )
        first = service.start_rebuild_index(
            dataset_id=dataset_id,
            background=True,
            access_context=writer,
        )
        second = service.start_rebuild_index(
            dataset_id=dataset_id,
            background=True,
            access_context=writer,
        )
        first_id = str((first.get("job") or {}).get("job_id") or "")
        second_id = str((second.get("job") or {}).get("job_id") or "")
        queued_status = service.status(dataset_id, access_context=writer)
        cancelled = service.cancel_rebuild_job(dataset_id, second_id, access_context=writer)
        drained = service.drain_rebuild_queue()
        final_status = service.status(dataset_id, access_context=writer)
        first_job = service.get_rebuild_job(dataset_id, first_id, access_context=writer)
        second_job = service.get_rebuild_job(dataset_id, second_id, access_context=writer)
        reloaded = DatasetRagApplicationService(
            embedder=lambda text: [float(len(text)), float(text.lower().count("xcauto"))],
            allowed_roots=[tmp_path],
            storage_path=storage_path,
            max_concurrent_rebuild_jobs=int(task.get("max_concurrent_rebuild_jobs") or 1),
            rebuild_workers_enabled=False,
        )
        reload_status = reloaded.status(dataset_id, access_context=writer)

    _check_equal(checks, "ingest.success", ingest.get("success"), True)
    _check_equal(checks, "first.job.status", (first.get("job") or {}).get("status"), "queued")
    _check_equal(
        checks, "first.job.queue_position", (first.get("job") or {}).get("queue_position"), 1
    )
    _check_equal(checks, "second.job.status", (second.get("job") or {}).get("status"), "queued")
    _check_equal(
        checks, "second.job.queue_position", (second.get("job") or {}).get("queue_position"), 2
    )
    queue = (
        queued_status.get("rebuild_queue")
        if isinstance(queued_status.get("rebuild_queue"), dict)
        else {}
    )
    _check_equal(checks, "queued_status.rebuild_queue.queued", queue.get("queued"), 2)
    _check_equal(
        checks,
        "queued_status.rebuild_queue.worker_enabled",
        queue.get("worker_enabled"),
        expected.get("worker_enabled"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "cancelled.job.status",
        (cancelled.get("job") or {}).get("status"),
        expected.get("cancelled_status"),
    )
    _check_equal(
        checks,
        "drained.drained_count",
        drained.get("drained_count"),
        expected.get("drained_count"),
    )
    _check_equal(
        checks,
        "first_job.job.status",
        (first_job.get("job") or {}).get("status"),
        expected.get("completed_status"),
    )
    _check_equal(
        checks,
        "second_job.job.status",
        (second_job.get("job") or {}).get("status"),
        expected.get("cancelled_status"),
    )
    final_queue = (
        final_status.get("rebuild_queue")
        if isinstance(final_status.get("rebuild_queue"), dict)
        else {}
    )
    _check_equal(
        checks,
        "final_queue.completed",
        final_queue.get("completed"),
        expected.get("completed_count"),
    )
    _check_equal(
        checks,
        "final_queue.cancelled",
        final_queue.get("cancelled"),
        expected.get("cancelled_count"),
    )
    _check_equal(checks, "final_queue.queued", final_queue.get("queued"), 0)
    reload_queue = (
        reload_status.get("rebuild_queue")
        if isinstance(reload_status.get("rebuild_queue"), dict)
        else {}
    )
    _check_equal(
        checks,
        "reload_queue.completed",
        reload_queue.get("completed"),
        expected.get("completed_count"),
    )
    _check_equal(
        checks,
        "reload_queue.cancelled",
        reload_queue.get("cancelled"),
        expected.get("cancelled_count"),
    )
    return _result(
        task,
        checks,
        {
            "ingest": ingest,
            "first": first,
            "second": second,
            "queued_status": queued_status,
            "cancelled": cancelled,
            "drained": drained,
            "final_status": final_status,
            "first_job": first_job,
            "second_job": second_job,
            "reload_status": reload_status,
        },
    )


def _run_dataset_rag_vector_backend_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.dataset_rag_app_service import DatasetRagApplicationService
    from app.infrastructure.rag.dataset_vector_index import DatasetVectorSQLiteIndex

    def embedder(text: str) -> list[float]:
        lowered = text.lower()
        return [
            float(lowered.count("xcauto")),
            float(lowered.count("deepseek")),
            float(len(lowered.split())),
        ]

    expected = dict(task.get("expected") or {})
    checks: list[dict[str, Any]] = []
    dataset_id = str(task.get("dataset_id") or "vector-eval")
    tenant_id = str(task.get("tenant_id") or "tenant-a")
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        storage_path = tmp_path / "dataset_store.json"
        vector_path = tmp_path / "dataset_vectors.sqlite"
        service = DatasetRagApplicationService(
            embedder=embedder,
            allowed_roots=[tmp_path],
            storage_path=storage_path,
            vector_index_backend_name="sqlite",
            vector_index_path=vector_path,
        )
        ingests: list[dict[str, Any]] = []
        for document in list(task.get("documents") or []):
            if not isinstance(document, dict):
                continue
            ingests.append(
                service.ingest_document(
                    dataset_id=dataset_id,
                    tenant_id=str(document.get("tenant_id") or tenant_id),
                    source=str(document.get("source") or "policy.md"),
                    text=str(document.get("text") or ""),
                    chunk_strategy=str(document.get("chunk_strategy") or "fixed"),
                    metadata=dict(document.get("metadata") or {}),
                )
            )
        answer = service.answer(
            dataset_id=dataset_id,
            tenant_id=tenant_id,
            version=str(task.get("version") or "latest"),
            metadata_filter=dict(task.get("metadata_filter") or {}),
            rerank=bool(task.get("rerank", True)),
            query=str(task.get("query") or ""),
            top_k=int(task.get("top_k") or 1),
        )
        status = service.status(dataset_id)
        backend = DatasetVectorSQLiteIndex(vector_path)
        backend_status = backend.status(dataset_id)
        backend_hits = backend.query(
            dataset_id,
            embedder(str(task.get("query") or "")),
            tenant_id=tenant_id,
            version=str(task.get("version") or "latest"),
            metadata_filter=dict(task.get("metadata_filter") or {}),
            top_k=5,
        )
        reloaded = DatasetRagApplicationService(
            embedder=embedder,
            allowed_roots=[tmp_path],
            storage_path=storage_path,
            vector_index_backend_name="sqlite",
            vector_index_path=vector_path,
        )
        reload_answer = reloaded.answer(
            dataset_id=dataset_id,
            tenant_id=tenant_id,
            version=str(task.get("version") or "latest"),
            metadata_filter=dict(task.get("metadata_filter") or {}),
            rerank=bool(task.get("rerank", True)),
            query=str(task.get("query") or ""),
            top_k=int(task.get("top_k") or 1),
        )
        reload_status = reloaded.status(dataset_id)

    _check_equal(checks, "ingest_count", len(ingests), expected.get("ingest_count"))
    _check_equal(checks, "all_ingests_success", all(item.get("success") for item in ingests), True)
    _check_equal(checks, "answer.success", answer.get("success"), True)
    _check_equal(
        checks,
        "answer.vector_backend_used",
        answer.get("vector_backend_used"),
        expected.get("vector_backend_used"),
    )
    _check_equal(
        checks,
        "answer.index.query_backend",
        (answer.get("index") or {}).get("query_backend"),
        expected.get("query_backend"),
    )
    if "answer_contains" in expected:
        checks.append(
            {
                "name": "answer_contains",
                "passed": str(expected.get("answer_contains") or "")
                in str(answer.get("answer") or ""),
                "actual": answer.get("answer"),
                "expected": expected.get("answer_contains"),
            }
        )
    if "answer_not_contains" in expected:
        checks.append(
            {
                "name": "answer_not_contains",
                "passed": str(expected.get("answer_not_contains") or "")
                not in str(answer.get("answer") or ""),
                "actual": answer.get("answer"),
                "expected": expected.get("answer_not_contains"),
            }
        )
    index = status.get("index") if isinstance(status.get("index"), dict) else {}
    _check_equal(
        checks,
        "status.index.vector_backend_name",
        index.get("vector_backend_name"),
        expected.get("vector_backend_name"),
    )
    _check_equal(
        checks,
        "status.index.vector_backend_persistent",
        index.get("vector_backend_persistent"),
        expected.get("vector_backend_persistent"),
    )
    _check_equal(
        checks,
        "status.index.vector_backend_sync_status",
        index.get("vector_backend_sync_status"),
        expected.get("vector_backend_sync_status"),
    )
    _check_equal(
        checks,
        "backend_status.index_exists",
        backend_status.get("index_exists"),
        True,
    )
    _check_equal(
        checks,
        "backend_status.chunk_count",
        backend_status.get("chunk_count"),
        status.get("chunk_count"),
    )
    first_hit_metadata = backend_hits[0].metadata if backend_hits else {}
    _check_equal(
        checks,
        "backend_hits[0].metadata.tenant_id",
        first_hit_metadata.get("tenant_id"),
        expected.get("tenant_id"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "backend_hits[0].metadata.document_version",
        first_hit_metadata.get("document_version"),
        expected.get("document_version"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "reload_answer.vector_backend_used",
        reload_answer.get("vector_backend_used"),
        expected.get("vector_backend_used"),
    )
    if "reload_answer_contains" in expected:
        checks.append(
            {
                "name": "reload_answer_contains",
                "passed": str(expected.get("reload_answer_contains") or "")
                in str(reload_answer.get("answer") or ""),
                "actual": reload_answer.get("answer"),
                "expected": expected.get("reload_answer_contains"),
            }
        )
    reload_index = (
        reload_status.get("index") if isinstance(reload_status.get("index"), dict) else {}
    )
    _check_equal(
        checks,
        "reload_status.index.vector_backend_chunk_count",
        reload_index.get("vector_backend_chunk_count"),
        status.get("chunk_count"),
    )
    return _result(
        task,
        checks,
        {
            "ingests": ingests,
            "answer": answer,
            "status": status,
            "backend_status": backend_status,
            "backend_hits": [
                {
                    "text": hit.text,
                    "score": hit.score,
                    "metadata": hit.metadata,
                    "source": hit.source,
                }
                for hit in backend_hits
            ],
            "reload_answer": reload_answer,
            "reload_status": reload_status,
        },
    )


def _run_agent_run_llm_trace_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.agent_orchestrator.chat_trace import attach_chat_trace_run
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.infrastructure.billing.model_usage import get_model_wallet, set_model_wallet_balance

    expected = dict(task.get("expected") or {})
    repo = InMemoryAgentRunRepository()
    payload = dict(task.get("payload") or {})
    market_calls: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp_dir:
        ledger_path = str(Path(tmp_dir) / "model_usage_ledger.json")
        env_patch = {"MODEL_USAGE_LEDGER_PATH": ledger_path, "MODEL_USAGE_WALLET_REQUIRED": ""}
        if str(task.get("wallet_backend") or "").strip().lower() == "market":
            env_patch.update(
                {
                    "MODEL_USAGE_WALLET_BACKEND": "market",
                    "MODEL_USAGE_MARKET_BASE_URL": str(
                        task.get("market_base_url") or "http://market.eval"
                    ),
                    "MODEL_USAGE_MARKET_AUTH_TOKEN": str(
                        task.get("market_auth_token") or "eval-market-token"
                    ),
                    "MODEL_USAGE_MARKET_YUAN_PER_COST_UNIT": str(
                        task.get("market_yuan_per_cost_unit") or "0.02"
                    ),
                }
            )
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env_patch, clear=False))
            stack.enter_context(
                patch(
                    "app.application.agent_orchestrator.chat_trace.get_agent_run_repository",
                    return_value=repo,
                )
            )
            if env_patch.get("MODEL_USAGE_WALLET_BACKEND") == "market":
                from app.infrastructure.billing import model_usage

                responses = _market_wallet_eval_responses(task)
                stack.enter_context(
                    patch.object(
                        model_usage.httpx,
                        "Client",
                        lambda *args, **kwargs: _EvalMarketWalletClient(responses, market_calls),
                    )
                )
            if "wallet_balance_units" in task:
                set_model_wallet_balance(
                    "eval-user",
                    int(task.get("wallet_balance_units") or 0),
                    reason="agent_eval",
                )
            result = attach_chat_trace_run(
                payload,
                message=str(task.get("message") or task.get("id") or ""),
                runtime_context={"source": "agent_eval", "task_id": str(task.get("id") or "")},
                user_id="eval-user",
                source="agent_eval",
                channel="eval_chat",
            )
            wallet_snapshot = get_model_wallet("eval-user")

    run = repo.get(str(result.get("run_id") or ""))
    checks: list[dict[str, Any]] = []
    _check_equal(checks, "run_attached", run is not None, expected.get("run_attached", True))
    if run is None:
        return _result(task, checks, {"payload": result})

    _check_equal(checks, "llm_call_count", len(run.llm_calls), expected.get("llm_call_count"))
    _check_equal(
        checks,
        "llm_token_total",
        run.metadata.get("llm_token_total"),
        expected.get("llm_token_total"),
    )
    _check_equal(
        checks,
        "llm_cost_units_total",
        run.metadata.get("llm_cost_units_total"),
        expected.get("llm_cost_units_total"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "ai_cost_units_total",
        run.metadata.get("ai_cost_units_total"),
        expected.get("ai_cost_units_total"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "model_wallet_balance_units",
        run.metadata.get("model_wallet_balance_units"),
        expected.get("model_wallet_balance_units"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "wallet.balance_units",
        wallet_snapshot.get("balance_units"),
        expected.get("wallet_balance_units"),
        skip_when_expected_missing=True,
    )
    for key in (
        "model_usage_entry_count",
        "model_usage_cost_units_total",
        "model_usage_ledger_status",
    ):
        _check_equal(
            checks,
            key,
            run.metadata.get(key),
            expected.get(key),
            skip_when_expected_missing=True,
        )
    _check_equal(
        checks,
        "model_wallet_balance_yuan",
        run.metadata.get("model_wallet_balance_yuan"),
        expected.get("model_wallet_balance_yuan"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "market_wallet_call_count",
        len(market_calls),
        expected.get("market_wallet_call_count"),
        skip_when_expected_missing=True,
    )
    if market_calls and "market_wallet_amount_yuan" in expected:
        _check_equal(
            checks,
            "market_wallet.calls[0].json.amount",
            (market_calls[0].get("json") or {}).get("amount"),
            expected.get("market_wallet_amount_yuan"),
        )
    if market_calls and "market_wallet_authorization" in expected:
        _check_equal(
            checks,
            "market_wallet.calls[0].headers.Authorization",
            (market_calls[0].get("headers") or {}).get("Authorization"),
            expected.get("market_wallet_authorization"),
        )
    if run.llm_calls:
        call = run.llm_calls[0]
        for key in (
            "provider_id",
            "provider",
            "model",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "cost_units",
            "billing_status",
            "billing_source",
        ):
            if key in expected:
                _check_equal(checks, f"llm_calls[0].{key}", getattr(call, key), expected.get(key))
        wallet_debit = (
            call.metadata.get("wallet_debit")
            if isinstance(call.metadata.get("wallet_debit"), dict)
            else {}
        )
        for key in ("status", "amount_yuan", "balance_after_yuan", "hold_no"):
            expected_key = f"wallet_debit_{key}"
            if expected_key in expected:
                _check_equal(
                    checks,
                    f"llm_calls[0].metadata.wallet_debit.{key}",
                    wallet_debit.get(key),
                    expected.get(expected_key),
                )
        preauthorize_hold = (
            wallet_debit.get("preauthorize", {}).get("hold", {})
            if isinstance(wallet_debit.get("preauthorize"), dict)
            else {}
        )
        settle_hold = (
            wallet_debit.get("settle", {}).get("hold", {})
            if isinstance(wallet_debit.get("settle"), dict)
            else {}
        )
        if "wallet_debit_preauthorize_status" in expected:
            _check_equal(
                checks,
                "llm_calls[0].metadata.wallet_debit.preauthorize.hold.status",
                preauthorize_hold.get("status") if isinstance(preauthorize_hold, dict) else None,
                expected.get("wallet_debit_preauthorize_status"),
            )
        if "wallet_debit_settle_status" in expected:
            _check_equal(
                checks,
                "llm_calls[0].metadata.wallet_debit.settle.hold.status",
                settle_hold.get("status") if isinstance(settle_hold, dict) else None,
                expected.get("wallet_debit_settle_status"),
            )
    _check_event_types(checks, run.events, list(expected.get("event_types") or []))
    return _result(
        task, checks, {"run": run.to_dict(), "payload": result, "market_calls": market_calls}
    )


def _run_agent_run_rag_trace_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.agent_orchestrator.chat_trace import attach_chat_trace_run
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    expected = dict(task.get("expected") or {})
    repo = InMemoryAgentRunRepository()
    payload = dict(task.get("payload") or {})
    with patch(
        "app.application.agent_orchestrator.chat_trace.get_agent_run_repository",
        return_value=repo,
    ):
        result = attach_chat_trace_run(
            payload,
            message=str(task.get("message") or task.get("id") or ""),
            runtime_context={"source": "agent_eval", "task_id": str(task.get("id") or "")},
            user_id="eval-user",
            source="agent_eval",
            channel="eval_chat",
        )

    run = repo.get(str(result.get("run_id") or ""))
    checks: list[dict[str, Any]] = []
    _check_equal(checks, "run_attached", run is not None, expected.get("run_attached", True))
    if run is None:
        return _result(task, checks, {"payload": result})

    _check_equal(
        checks,
        "retrieval_call_count",
        len(run.retrieval_calls),
        expected.get("retrieval_call_count"),
    )
    _check_equal(
        checks,
        "retrieval_chunk_count",
        run.metadata.get("retrieval_chunk_count"),
        expected.get("retrieval_chunk_count"),
    )
    _check_equal(
        checks, "citation_count", run.metadata.get("citation_count"), expected.get("citation_count")
    )
    if run.retrieval_calls:
        call = run.retrieval_calls[0]
        for key in ("query", "retriever", "source", "top_k", "status"):
            if key in expected:
                _check_equal(
                    checks, f"retrieval_calls[0].{key}", getattr(call, key), expected.get(key)
                )
        if "first_citation_source" in expected:
            first_source = str((call.citations[0] if call.citations else {}).get("source") or "")
            _check_equal(
                checks,
                "retrieval_calls[0].citations[0].source",
                first_source,
                expected.get("first_citation_source"),
            )
    _check_event_types(checks, run.events, list(expected.get("event_types") or []))
    return _result(task, checks, {"run": run.to_dict(), "payload": result})


def _run_agent_run_artifact_trace_task(task: dict[str, Any]) -> dict[str, Any]:
    from app.application.agent_orchestrator.chat_trace import attach_chat_trace_run
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.dataset_rag_app_service import (
        get_dataset_rag_app_service,
        reset_dataset_rag_app_service_for_tests,
    )

    expected = dict(task.get("expected") or {})
    repo = InMemoryAgentRunRepository()
    payload = copy.deepcopy(dict(task.get("payload") or {}))
    answer_result: dict[str, Any] = {}
    reload_answer_result: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        tmp_path = Path(tmp_dir)
        storage_path = tmp_path / "dataset_store.json"
        if str(task.get("file_kind") or "").lower() == "pdf":
            source = str(task.get("source") or "artifact.pdf")
            file_path = tmp_path / source
            file_path.write_bytes(_minimal_pdf_bytes(str(task.get("document_text") or "")))
            _inject_file_analysis_path(payload, file_path, source)
        with ExitStack() as stack:
            stack.enter_context(
                patch.dict(
                    os.environ,
                    {
                        "DATASET_RAG_STORE_PATH": str(storage_path),
                        "DATASET_RAG_VECTOR_INDEX_PATH": str(tmp_path / "vectors.sqlite3"),
                    },
                    clear=False,
                )
            )
            reset_dataset_rag_app_service_for_tests()
            dataset = get_dataset_rag_app_service()
            ingest = stack.enter_context(
                patch.object(dataset, "ingest_document", wraps=dataset.ingest_document)
            )
            stack.enter_context(
                patch(
                    "app.application.agent_orchestrator.chat_trace.get_agent_run_repository",
                    return_value=repo,
                )
            )
            result = attach_chat_trace_run(
                payload,
                message=str(task.get("message") or task.get("id") or ""),
                runtime_context={
                    "source": "agent_eval",
                    "task_id": str(task.get("id") or ""),
                    **dict(task.get("runtime_context") or {}),
                },
                user_id="eval-user",
                source="agent_eval",
                channel="eval_chat",
            )
            trace_ingest_calls = ingest.call_count
            trace_store_exists = storage_path.exists()
            if expected.get("dataset_query"):
                answer_result = get_dataset_rag_app_service().answer(
                    dataset_id=str(expected.get("dataset_id") or "user_eval-user"),
                    query=str(expected.get("dataset_query") or ""),
                    top_k=int(expected.get("dataset_top_k") or 5),
                )
                reset_dataset_rag_app_service_for_tests()
                reload_answer_result = get_dataset_rag_app_service().answer(
                    dataset_id=str(expected.get("dataset_id") or "user_eval-user"),
                    query=str(expected.get("dataset_query") or ""),
                    top_k=int(expected.get("dataset_top_k") or 5),
                )
            reset_dataset_rag_app_service_for_tests()

    run = repo.get(str(result.get("run_id") or ""))
    checks: list[dict[str, Any]] = []
    _check_equal(checks, "run_attached", run is not None, expected.get("run_attached", True))
    if run is None:
        return _result(task, checks, {"payload": result})

    if expected.get("display_only"):
        _check_equal(checks, "trace_sink_calls", trace_ingest_calls, 0)
        _check_equal(checks, "trace_store_created", trace_store_exists, False)
        _check_equal(
            checks,
            "trace_has_no_ingest_event",
            any(event.event_type == "dataset.ingested" for event in run.events),
            False,
        )
        _check_equal(checks, "trace_ingest_count", run.metadata.get("dataset_ingest_count", 0), 0)
    _check_equal(checks, "artifact_count", len(run.artifacts), expected.get("artifact_count"))
    _check_equal(
        checks,
        "metadata.artifact_count",
        run.metadata.get("artifact_count"),
        expected.get("artifact_count"),
    )
    if run.artifacts:
        artifact = run.artifacts[0]
        for key in ("artifact_type", "source", "uri", "mime_type"):
            if key in expected:
                _check_equal(
                    checks, f"artifacts[0].{key}", getattr(artifact, key), expected.get(key)
                )
        if "first_field_name" in expected:
            first_field_name = str(
                (artifact.fields[0] if artifact.fields else {}).get("name") or ""
            )
            _check_equal(
                checks,
                "artifacts[0].fields[0].name",
                first_field_name,
                expected.get("first_field_name"),
            )
    _check_equal(
        checks,
        "metadata.dataset_ingest_count",
        run.metadata.get("dataset_ingest_count"),
        expected.get("dataset_ingest_count"),
        skip_when_expected_missing=True,
    )
    _check_equal(
        checks,
        "metadata.dataset_ids",
        run.metadata.get("dataset_ids"),
        expected.get("dataset_ids"),
        skip_when_expected_missing=True,
    )
    ingests = [item for item in run.metadata.get("dataset_ingests", []) if isinstance(item, dict)]
    if ingests:
        for key in ("dataset_id", "parser", "source"):
            expected_key = f"dataset_ingest_{key}"
            if expected_key in expected:
                _check_equal(
                    checks,
                    f"metadata.dataset_ingests[0].{key}",
                    ingests[0].get(key),
                    expected.get(expected_key),
                )
    if "dataset_answer_contains" in expected:
        checks.append(
            {
                "name": "dataset_answer_contains",
                "passed": str(expected.get("dataset_answer_contains") or "")
                in str(answer_result.get("answer") or ""),
                "actual": answer_result.get("answer"),
                "expected": expected.get("dataset_answer_contains"),
            }
        )
    if "dataset_reload_answer_contains" in expected:
        checks.append(
            {
                "name": "dataset_reload_answer_contains",
                "passed": str(expected.get("dataset_reload_answer_contains") or "")
                in str(reload_answer_result.get("answer") or ""),
                "actual": reload_answer_result.get("answer"),
                "expected": expected.get("dataset_reload_answer_contains"),
            }
        )
    _check_event_types(checks, run.events, list(expected.get("event_types") or []))
    return _result(
        task,
        checks,
        {
            "run": run.to_dict(),
            "payload": result,
            "dataset_answer": answer_result,
            "dataset_reload_answer": reload_answer_result,
        },
    )


def _run_multimodal_autonomous_plan_task(task: dict[str, Any]) -> dict[str, Any]:
    # 脚本直跑时 sys.path[0] 为本目录，测试导入时为 assets/evals 下的 evals 包
    try:
        from evals.owned_attachment_eval import run_owned_attachment_task
    except ModuleNotFoundError:
        from owned_attachment_eval import run_owned_attachment_task

    return run_owned_attachment_task(task)


def _run_excel_vector_route_agent_task(task: dict[str, Any]) -> dict[str, Any]:
    from fastapi import FastAPI

    from app.fastapi_routes.excel_vector import router

    expected = dict(task.get("expected") or {})
    action = str(task.get("route_action") or "ingest").strip().lower()
    repo = _fixture_run_repository()
    app = FastAPI()
    app.include_router(router)
    client = _route_contract_client(app, task, repo)

    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        env_patch = {
            "MODEL_USAGE_LEDGER_PATH": str(Path(tmp_dir) / "usage.json"),
            "MODEL_USAGE_WALLET_BACKEND": "audit",
            "MODEL_USAGE_WALLET_REQUIRED": "",
        }
        with ExitStack() as stack:
            stack.enter_context(_route_auth_fixture(client, repo))
            stack.enter_context(patch.dict(os.environ, env_patch, clear=False))
            stack.enter_context(
                patch(
                    "app.application.agent_orchestrator.orchestrator.get_agent_run_repository",
                    return_value=repo,
                )
            )
            if action == "query":
                service = Mock()
                service.query.return_value = dict(
                    task.get("mock_query_result")
                    or {
                        "success": True,
                        "index_id": "idx-eval",
                        "query": "5003",
                        "hits": [{"score": 0.91, "row": {"model_number": "5003"}}],
                    }
                )
                stack.enter_context(
                    patch(
                        "app.fastapi_routes.excel_vector.get_excel_vector_search_app_service",
                        return_value=service,
                    )
                )
                response = client.post(
                    "/api/excel/vector/query",
                    json=dict(
                        task.get("body") or {"index_id": "idx-eval", "query": "5003", "top_k": 3}
                    ),
                )
            else:
                service = Mock()
                service.ingest_excel.return_value = dict(
                    task.get("mock_ingest_result")
                    or {
                        "success": True,
                        "index_id": "idx-eval",
                        "chunk_count": 2,
                        "row_count": 8,
                    }
                )
                stack.enter_context(
                    patch(
                        "app.fastapi_routes.excel_vector.get_excel_vector_ingest_app_service",
                        return_value=service,
                    )
                )
                response = client.post(
                    "/api/excel/vector/ingest",
                    json=dict(
                        task.get("body")
                        or {
                            "file_path": "/tmp/products.xlsx",
                            "index_name": "products",
                        }
                    ),
                )

    payload = response.json()
    run = repo.get(str(payload.get("run_id") or payload.get("agent_run_id") or ""))
    checks: list[dict[str, Any]] = []
    _check_equal(checks, "status_code", response.status_code, expected.get("status_code"))
    _check_equal(checks, "payload.success", payload.get("success"), expected.get("success"))
    _check_equal(
        checks,
        "payload.run_id_present",
        bool(payload.get("run_id") and payload.get("agent_run_id")),
        expected.get("run_id_present"),
        skip_when_expected_missing=True,
    )
    _check_equal(checks, "run_attached", run is not None, expected.get("run_attached", True))
    if run is not None:
        _check_equal(checks, "run.status", run.status, expected.get("run_status"))
        _check_equal(checks, "run.intent", run.intent, expected.get("intent"))
        _check_equal(
            checks, "tool_call_count", len(run.tool_calls), expected.get("tool_call_count")
        )
        _check_tool_calls(checks, run.tool_calls, list(expected.get("tool_calls") or []))
    return _result(
        task,
        checks,
        {
            "response": payload,
            "dispatch_count": service.query.call_count
            if action == "query"
            else service.ingest_excel.call_count,
            "run": run.to_dict() if run is not None else None,
        },
        route_contract=client,
    )


def _run_ocr_route_agent_task(task: dict[str, Any]) -> dict[str, Any]:
    from fastapi import FastAPI

    from app.fastapi_routes.ocr import router
    from app.infrastructure.auth.dependencies import get_logged_in_user

    expected = dict(task.get("expected") or {})
    action = str(task.get("route_action") or "recognize").strip().lower()
    repo = _fixture_run_repository()
    service = Mock()
    service.recognize_file.return_value = dict(
        task.get("mock_recognize_result")
        or {
            "success": True,
            "message": "识别成功",
            "text": "购货单位：ACME Trading",
            "file_path": "/tmp/label.png",
        }
    )
    service.extract_structured_data.return_value = dict(
        task.get("mock_extract_result") or {"purchase_unit": "ACME Trading"}
    )
    service.analyze_text.return_value = dict(
        task.get("mock_analyze_result") or {"text_type": "order", "confidence": 0.67}
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_logged_in_user] = lambda: Mock(
        id=str(task.get("user_id") or "eval-user"), is_active=True
    )
    client = _route_contract_client(app, task, repo)

    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        env_patch = {
            "MODEL_USAGE_LEDGER_PATH": str(Path(tmp_dir) / "usage.json"),
            "MODEL_USAGE_WALLET_BACKEND": "audit",
            "MODEL_USAGE_WALLET_REQUIRED": "",
        }
        with ExitStack() as stack:
            stack.enter_context(_route_auth_fixture(client, repo))
            stack.enter_context(patch.dict(os.environ, env_patch, clear=False))
            stack.enter_context(
                patch(
                    "app.application.agent_orchestrator.orchestrator.get_agent_run_repository",
                    return_value=repo,
                )
            )
            stack.enter_context(
                patch("app.fastapi_routes.ocr._get_ocr_service", return_value=service)
            )
            if action == "analyze":
                response = client.post(
                    "/api/ocr/analyze",
                    json=dict(
                        task.get("body") or {"text": "订单编号：SO-1\n购货单位：ACME Trading"}
                    ),
                )
            elif action == "extract":
                response = client.post(
                    "/api/ocr/extract",
                    json=dict(task.get("body") or {"text": "购货单位：ACME Trading"}),
                )
            else:
                path = (
                    "/api/ocr/recognize-and-extract"
                    if action == "recognize_and_extract"
                    else "/api/ocr/recognize"
                )
                response = client.post(
                    path,
                    data=dict(task.get("form") or {"file_path": "/tmp/label.png"}),
                )

    payload = response.json()
    run = repo.get(str(payload.get("run_id") or payload.get("agent_run_id") or ""))
    checks: list[dict[str, Any]] = []
    _check_equal(checks, "status_code", response.status_code, expected.get("status_code"))
    _check_equal(checks, "payload.success", payload.get("success"), expected.get("success"))
    _check_equal(
        checks,
        "payload.run_id_present",
        bool(payload.get("run_id") and payload.get("agent_run_id")),
        expected.get("run_id_present"),
        skip_when_expected_missing=True,
    )
    _check_equal(checks, "run_attached", run is not None, expected.get("run_attached", True))
    if run is not None:
        _check_equal(checks, "run.status", run.status, expected.get("run_status"))
        _check_equal(checks, "run.intent", run.intent, expected.get("intent"))
        _check_equal(
            checks, "tool_call_count", len(run.tool_calls), expected.get("tool_call_count")
        )
        _check_equal(
            checks,
            "artifact_count",
            len(run.artifacts),
            expected.get("artifact_count"),
            skip_when_expected_missing=True,
        )
        _check_tool_calls(checks, run.tool_calls, list(expected.get("tool_calls") or []))
    return _result(
        task,
        checks,
        {
            "response": payload,
            "run": run.to_dict() if run is not None else None,
        },
        route_contract=client,
    )


def _run_business_ocr_route_agent_task(task: dict[str, Any]) -> dict[str, Any]:
    from fastapi import FastAPI

    from app.fastapi_routes.business_api import router

    expected = dict(task.get("expected") or {})
    repo = _fixture_run_repository()
    ocr_domain = Mock()
    ocr_domain.emit_ocr_requested.return_value = bool(task.get("mock_publish_result", True))
    app = FastAPI()
    app.include_router(router)
    client = _route_contract_client(app, task, repo)

    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        env_patch = {
            "FHD_BUSINESS_API_KEY": "",
            "MODEL_USAGE_LEDGER_PATH": str(Path(tmp_dir) / "usage.json"),
            "MODEL_USAGE_WALLET_BACKEND": "audit",
            "MODEL_USAGE_WALLET_REQUIRED": "",
        }
        with ExitStack() as stack:
            stack.enter_context(_route_auth_fixture(client, repo))
            stack.enter_context(patch.dict(os.environ, env_patch, clear=False))
            stack.enter_context(
                patch(
                    "app.application.agent_orchestrator.orchestrator.get_agent_run_repository",
                    return_value=repo,
                )
            )
            stack.enter_context(
                patch("app.neuro_bus.domains.ocr_domain.get_ocr_domain", return_value=ocr_domain)
            )
            response = client.post(
                "/api/business/ocr/recognize",
                json=dict(
                    task.get("body")
                    or {
                        "request_id": "ocr-req-eval",
                        "image_url": "https://example.invalid/label.png",
                        "ocr_type": "invoice",
                        "user_id": str(task.get("user_id") or "eval-user"),
                    }
                ),
            )

    payload = response.json()
    run = repo.get(str(payload.get("run_id") or payload.get("agent_run_id") or ""))
    checks: list[dict[str, Any]] = []
    _check_equal(checks, "status_code", response.status_code, expected.get("status_code"))
    _check_equal(checks, "payload.success", payload.get("success"), expected.get("success"))
    original_output = run.steps[0].output if run is not None and run.steps else {}
    _check_equal(
        checks, "original_receipt.event", original_output.get("event"), expected.get("event")
    )
    _check_equal(
        checks,
        "original_receipt.published",
        original_output.get("published"),
        expected.get("published"),
    )
    _check_equal(
        checks,
        "payload.run_id_present",
        bool(payload.get("run_id") and payload.get("agent_run_id")),
        expected.get("run_id_present"),
        skip_when_expected_missing=True,
    )
    _check_equal(checks, "run_attached", run is not None, expected.get("run_attached", True))
    if run is not None:
        _check_equal(checks, "run.status", run.status, expected.get("run_status"))
        _check_equal(checks, "run.intent", run.intent, expected.get("intent"))
        _check_equal(
            checks, "tool_call_count", len(run.tool_calls), expected.get("tool_call_count")
        )
        _check_tool_calls(checks, run.tool_calls, list(expected.get("tool_calls") or []))
        _check_event_types(checks, run.events, list(expected.get("event_types") or []))
    return _result(
        task,
        checks,
        {
            "response": payload,
            "run": run.to_dict() if run is not None else None,
            "publish_call_count": ocr_domain.emit_ocr_requested.call_count,
        },
        route_contract=client,
    )
