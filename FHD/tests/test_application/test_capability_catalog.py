"""Execution, model and AIOPEN discovery share a live account contract."""

from __future__ import annotations

from copy import deepcopy

import pytest
from fastapi import FastAPI

from app.application.agent_orchestrator import tool_spec
from app.application.capability_catalog import (
    capability_entries,
    discover_capabilities,
    workflow_registry,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_projection_preserves_execution_schema_and_cannot_mutate_authority():
    registry = workflow_registry()
    spec = tool_spec.get_tool_action_spec("customers", "create")
    assert registry["customers"]["actions"]["create"]["input_schema"] == spec.input_schema
    registry["customers"]["actions"]["create"]["input_schema"]["required"] = []
    assert tool_spec.get_tool_action_spec("customers", "create").required_params == ["unit_name"]
    assert "import_excel_to_database" not in registry
    assert "aiopen" not in registry
    ids = [entry["capability_id"] for entry in capability_entries()]
    assert len(ids) == len(set(ids))
    assert ids.count("catalog_products_v1.append_price") == 1


def test_execution_projection_includes_only_supported_screen_actions():
    from app.application.workflow.planning_graph_policy import validate_required_params
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.application.workflow_registry_app import get_workflow_tool_registry

    assert "aiopen" not in get_workflow_tool_registry()
    registry = get_workflow_tool_registry(include_aiopen=True)
    actions = registry["aiopen"]["actions"]
    assert {"ui_sessions", "ui_snapshot", "ui_type", "ui_verify"} <= actions.keys()
    assert (
        actions["ui_type"]["input_schema"]
        == tool_spec.get_tool_action_spec("aiopen", "ui_type").input_schema
    )
    for action in ("chat", "api_call", "operation_call"):
        assert action not in actions
        plan = PlanGraph(
            "recursive", "must not reenter", nodes=[WorkflowNode("action", "aiopen", action)]
        )
        assert validate_required_params(plan, registry) == (
            f"节点 action 使用未授权动作: aiopen.{action}"
        )
    assert "aiopen" not in workflow_registry()


def test_execution_screen_projection_rechecks_live_actor_authority(trusted_actor):
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.db.models.permission import Role

    actor = trusted_actor(permissions=["aiopen.ui_snapshot"])
    registry = workflow_registry(actor.context, include_aiopen=True)
    assert set(registry["aiopen"]["actions"]) == {"ui_snapshot"}
    assert actor_tool_denial("aiopen", "ui_snapshot", actor.context) is None
    with actor.factory.begin() as db:
        db.query(Role).filter_by(name="user").one().permissions = []
    assert "aiopen" not in workflow_registry(actor.context, include_aiopen=True)
    assert actor_tool_denial("aiopen", "ui_snapshot", actor.context) is not None
    assert workflow_registry({"user_id": str(actor.user_id)}, include_aiopen=True) == {}


def test_discovery_uses_live_permissions_and_entity_scope(trusted_actor):
    actor = trusted_actor(permissions=["customer.view"])
    result = discover_capabilities(actor.context, limit=500)
    assert result["success"]
    capabilities = {entry["capability_id"]: entry for entry in result["capabilities"]}
    assert "customers.query" in capabilities
    assert "customers.create" not in capabilities
    read = capabilities["business_db.read"]
    assert read["input_schema"]["properties"]["entity"]["enum"] == ["customers"]
    assert "business_db.write" not in capabilities
    from app.application.capability_catalog import authorized_tool_specs

    model_read = authorized_tool_specs(actor.context)[("business_db", "read")]
    assert model_read.input_schema["properties"]["entity"]["enum"] == ["customers"]
    assert result["employees"] == []

    from app.db.models.permission import Role

    with actor.factory.begin() as db:
        db.query(Role).filter_by(name="user").one().permissions = []
    refreshed = discover_capabilities(actor.context, limit=500)
    assert refreshed["success"]
    assert "customers.query" not in {row["capability_id"] for row in refreshed["capabilities"]}
    assert "business_db.read" not in {row["capability_id"] for row in refreshed["capabilities"]}


def test_platform_discovery_and_admission_share_current_approval_policy(trusted_actor, monkeypatch):
    import json
    from unittest.mock import Mock

    from app.application.tools.registered_capabilities import execute_registered_capability
    from app.application.workflow.approval_service import ApprovalService
    from app.infrastructure.tenant_scope import tenant_scope

    actor = trusted_actor(tenant_id=None, role="admin", tier="admin")
    registry = workflow_registry(actor.context)
    assert "list" in registry["print"]["actions"]
    assert "print_document" not in registry["print"]["actions"]
    assert "batch_delete" not in (registry.get("products") or {}).get("actions", {})
    assert discover_capabilities(actor.context)["employees"] == []
    monkeypatch.setattr(
        ApprovalService,
        "get_approval_required_nodes",
        lambda self, plan: [
            node for node in plan.nodes if (node.tool_id, node.action) == ("print", "list")
        ],
    )
    assert "list" not in (workflow_registry(actor.context).get("print") or {}).get("actions", {})
    publish = Mock(side_effect=AssertionError("unpersistable approval cannot publish a task"))
    monkeypatch.setattr("app.application.agent_orchestrator.unified_task.publish_task_run", publish)
    with tenant_scope(None):
        response = json.loads(
            execute_registered_capability(
                {"tool_id": "print", "action": "list", "params": {}},
                runtime_context={**actor.context, "idempotency_key": "original-call"},
            )
        )
    assert response["error_code"] == "approval_scope_required"
    assert response["execution_status"] == "not_started"
    publish.assert_not_called()


def test_tenant_admin_cannot_discover_global_unit_product_upload_import(trusted_actor):
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    actor = trusted_actor(role="admin", tier="admin")
    spec = tool_spec.get_tool_action_spec("unit_products_import", "execute_import")
    assert spec.policy["data_scope"] == "legacy_global"
    assert "unit_products_import" not in workflow_registry(actor.context)
    denial = actor_tool_denial("unit_products_import", "execute_import", actor.context)
    assert denial["reason"] == "legacy_store_not_scoped"


@pytest.mark.parametrize("context", [{}, {"user_id": "1", "tenant_id": "7", "role": "admin"}])
def test_discovery_never_accepts_unbound_identity(context):
    result = discover_capabilities(context)
    assert result["success"] is False
    assert result["capabilities"] == result["employees"] == []


def test_expired_session_does_not_reuse_catalog(trusted_actor):
    from app.db.models.user import User

    actor = trusted_actor(permissions=["customer.view"])
    assert discover_capabilities(actor.context)["success"]
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).is_active = False
    result = discover_capabilities(actor.context)
    assert result["success"] is False
    assert not result["capabilities"]


def test_employee_and_tenant_constraints_share_execution_gate(trusted_actor, monkeypatch):
    from app.application.agent_orchestrator import tool_permission
    from app.application.employee_runtime import loader

    actor = trusted_actor(permissions=["customer.view", "employee.list", "employee.execute"])
    monkeypatch.setattr(tool_permission, "_TENANT_TOOLS", {"tasks": {"88"}})
    monkeypatch.setattr(loader, "resolve_pack_dir", lambda pack_id: pack_id)
    monkeypatch.setattr(loader, "pack_has_direct_python_runtime", lambda _: True)
    monkeypatch.setattr(
        loader, "verify_direct_python_pack_trust", lambda path: (path != "untrusted", "test")
    )
    monkeypatch.setattr(
        "app.mod_sdk.employee_directory.build_employee_directory",
        lambda **kwargs: [
            {"pack_id": "ready", "runtime_ok": True},
            {"pack_id": "prompt-only", "runtime_ok": False},
            {"pack_id": "disabled", "runtime_ok": True, "enabled": False},
            {"pack_id": "untrusted", "runtime_ok": True},
        ],
    )
    result = discover_capabilities(actor.context, limit=500)
    assert [row["employee_id"] for row in result["employees"]] == ["ready"]
    assert "tasks.query" not in {row["capability_id"] for row in result["capabilities"]}
    narrowed = discover_capabilities(
        {**actor.context, "employee_tool_allowlist": ["business_db.read"]}
    )
    assert narrowed["employees"] == []
    assert {row["capability_id"] for row in narrowed["capabilities"]} == {"business_db.read"}


def test_aiopen_catalog_is_the_same_authority_and_routes_are_not_write_capabilities(trusted_actor):
    from app.application.aiopen.catalog_builder import get_catalog

    actor = trusted_actor(permissions=["customer.view"])
    app = FastAPI()

    @app.post("/api/customers")
    def create_customer():
        raise AssertionError("Discovery must not execute")

    catalog = get_catalog(app, actor.context)
    route = next(row for row in catalog["operations"] if row["path"] == "/api/customers")
    assert route["kind"] == "http_resource"
    assert route["executable"] is False
    canonical = next(
        row for row in catalog["operations"] if row["operation_id"] == "capability.business_db.read"
    )
    assert canonical["scope"] == "capability.business_db.read"
    assert (
        canonical["input_schema"]
        == workflow_registry(actor.context)["business_db"]["actions"]["read"]["input_schema"]
    )
    assert canonical["version"] == tool_spec.get_tool_action_spec("business_db", "read").version
    assert "capability.customers.create" not in {
        row["operation_id"] for row in catalog["operations"]
    }


def test_mcp_schema_and_exact_name_survive_all_projections(monkeypatch):
    schema = {
        "type": "object",
        "properties": {"query": {"type": "integer", "minimum": 1}},
        "required": ["query"],
    }
    raw = {
        "mcp__demo": {
            "description": "demo",
            "actions": {
                "search": {
                    "risk": "high",
                    "input_schema": schema,
                    "required_params": ["query"],
                }
            },
        }
    }
    monkeypatch.setattr(
        "resources.config.risk_actions_loader.get_workflow_tools_from_registry", lambda: {}
    )
    monkeypatch.setattr(
        "app.application.tools.mcp.registry.merge_mcp_tools", lambda registry: deepcopy(raw)
    )
    assert tool_spec.validate_tool_call("mcp__demo", "search", {"query": 2}).ok
    assert not tool_spec.validate_tool_call("mcp__demo", "search", {"query": "wrong"}).ok
    assert not tool_spec.validate_tool_call("mcp__demo", "query", {"query": 2}).ok
    assert workflow_registry()["mcp__demo"]["actions"]["search"]["input_schema"] == schema
    raw.clear()
    assert "mcp__demo" not in workflow_registry()


def test_duplicate_normalized_action_rejected_instead_of_overwriting(monkeypatch):
    monkeypatch.setattr(
        "resources.config.risk_actions_loader.get_workflow_tools_from_registry",
        lambda: {"example": {"actions": {"search": {"risk": "low"}, "query": {"risk": "high"}}}},
    )
    monkeypatch.setattr(
        "app.application.tools.mcp.registry.merge_mcp_tools", lambda registry: registry
    )
    with pytest.raises(ValueError, match="Duplicate capability identity"):
        tool_spec.build_tool_specs_v2()


def test_provider_refresh_replaces_old_risk_and_removed_actions():
    from app.domain.autonomy.risk_policy import RiskPolicyCatalog

    policy = RiskPolicyCatalog()
    policy.register_actions(
        "mcp__demo", actions={"search": {"risk": "low"}, "removed": {"risk": "low"}}
    )
    policy.register_actions(
        "mcp__demo", actions={"search": {"risk": "high", "requires_write_approval": True}}
    )
    assert policy.get_action_spec("mcp__demo", "search")["risk"] == "high"
    assert policy.requires_write_approval("mcp__demo", "search")
    assert policy.get_action_spec("mcp__demo", "removed") is None
    with pytest.raises(ValueError, match="Duplicate capability definition"):
        policy.register_actions("customers", actions={"query": {"risk": "high"}})


def test_discovery_digest_binds_actor_narrowed_schema(trusted_actor):
    from app.application.capability_catalog import authorized_tool_specs

    actor = trusted_actor(permissions=["customer.view"])
    rows = {row["capability_id"]: row for row in capability_entries(actor.context)}
    spec = authorized_tool_specs(actor.context)[("business_db", "read")]
    row = rows["business_db.read"]
    assert row["contract_digest"] == row["schema_digest"] == spec.schema_digest
    assert (
        row["schema_digest"] != tool_spec.get_tool_action_spec("business_db", "read").schema_digest
    )
    assert row["source"]["authority"] == "ToolActionSpecV2"
    assert row["health_status"] == "unknown"


def test_discovery_trace_uses_existing_provider_and_excludes_task_and_credential_bodies(
    trusted_actor, monkeypatch
):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON

    from app.application.employee_runtime import loader
    from app.infrastructure.llm import trace_store

    provider, exporter = TracerProvider(sampler=ALWAYS_ON), InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace_store, "get_runtime_tracer", provider.get_tracer)
    row = {
        "pack_id": "specialist",
        "capability_id": "employee.specialist.execute",
        "label": "Specialist",
        "runtime_ok": True,
        "enabled": True,
        "version": "2.1",
        "contract_digest": "a" * 64,
        "declared_tool_ids": ["customers.query"],
        "health_status": "unknown",
        "qualifications": ["private-qualification-body"],
        "verified_qualifications": [],
        "source": {"kind": "employee", "id": "specialist", "authority": "EmployeeDirectory"},
    }
    monkeypatch.setattr(
        "app.mod_sdk.employee_directory.build_employee_directory", lambda **kwargs: [deepcopy(row)]
    )
    monkeypatch.setattr(loader, "resolve_pack_dir", lambda _: "signed-fixture")
    monkeypatch.setattr(loader, "pack_has_direct_python_runtime", lambda _: True)
    monkeypatch.setattr(loader, "verify_direct_python_pack_trust", lambda _: (True, "fixture"))
    actor = trusted_actor(permissions=["employee.list", "employee.execute", "customer.view"])
    try:
        result = discover_capabilities(
            {**actor.context, "message": "private-task-body", "api_key": "private-credential-body"}
        )
        discover_capabilities(actor.context, query="private-query-body")
        spans = exporter.get_finished_spans()
        catalog = next(
            span
            for span in spans
            if span.attributes["xcagi.discovery.kind"] == "catalog"
            and span.attributes["xcagi.discovery.employee_count"] == 1
        )
        assert result["success"] and catalog.attributes["xcagi.discovery.success"] is True
        assert catalog.attributes["xcagi.discovery.capability_count"] == result["capability_count"]
        employee = next(
            event.attributes
            for event in catalog.events
            if event.attributes["capability.id"] == "employee.specialist.execute"
        )
        assert employee["capability.contract_digest"] == "a" * 64
        assert employee["capability.version"] == "2.1"
        assert employee["capability.source.authority"] == "EmployeeDirectory"
        assert employee["capability.health_status"] == "unknown"
        assert employee["capability.qualifications.declared_count"] == 1
        assert employee["capability.qualifications.verified_count"] == 0
        assert any(
            span.parent is not None and span.parent.span_id == catalog.context.span_id
            for span in spans
            if span.attributes["xcagi.discovery.kind"] == "employees"
        )
        exported = repr(
            [
                (dict(span.attributes), [dict(event.attributes) for event in span.events])
                for span in spans
            ]
        )
        for secret in (
            "private-task-body",
            "private-credential-body",
            "private-query-body",
            "private-qualification-body",
        ):
            assert secret not in exported
    finally:
        provider.shutdown()


@pytest.mark.parametrize("failure", ["start", "record", "end"])
def test_discovery_telemetry_failure_cannot_change_live_authorization(
    trusted_actor, monkeypatch, failure
):
    from contextlib import contextmanager

    from app.infrastructure.llm import trace_store

    class FailingTelemetry:
        @contextmanager
        def start_as_current_span(self, *args, **kwargs):
            if failure == "start":
                raise OSError("telemetry unavailable")
            yield self
            if failure == "end":
                raise RuntimeError("exporter failed")

        def set_attribute(self, *args):
            if failure == "record":
                raise RuntimeError("invalid exporter")

        def add_event(self, *args):
            pass

    monkeypatch.setattr(trace_store, "get_runtime_tracer", lambda _: FailingTelemetry())
    actor = trusted_actor(permissions=["customer.view"])
    result = discover_capabilities(actor.context)
    assert result["success"] is True
    assert "customers.query" in {row["capability_id"] for row in result["capabilities"]}
    denied = discover_capabilities({"user_id": str(actor.user_id)})
    assert denied["success"] is False
    assert denied["capabilities"] == denied["employees"] == []


def test_employee_lookup_rechecks_digest_install_and_live_permissions(trusted_actor, monkeypatch):
    from app.application.capability_catalog import authorized_employee
    from app.application.employee_runtime import loader
    from app.db.models.permission import Role

    actor = trusted_actor(permissions=["employee.list", "employee.execute", "customer.view"])
    row = {
        "pack_id": "new-specialist",
        "runtime_ok": True,
        "enabled": True,
        "contract_digest": "version-one",
        "declared_tool_ids": ["customers.query", "customers.create"],
    }
    installed = [row]
    monkeypatch.setattr(
        "app.mod_sdk.employee_directory.build_employee_directory",
        lambda **kwargs: deepcopy(installed),
    )
    monkeypatch.setattr(loader, "resolve_pack_dir", lambda _: "signed-fixture")
    monkeypatch.setattr(loader, "pack_has_direct_python_runtime", lambda _: True)
    monkeypatch.setattr(
        loader, "verify_direct_python_pack_trust", lambda _: (True, "signed-fixture")
    )
    first = authorized_employee(actor.context, "new-specialist", "version-one")
    assert first["authorized"] is True
    assert first["authorized_tool_ids"] == ["customers.query"]
    row["contract_digest"] = "version-two"
    assert authorized_employee(actor.context, "new-specialist", "version-one") is None
    assert authorized_employee(actor.context, "new-specialist", "version-two") is not None
    row["enabled"] = False
    assert authorized_employee(actor.context, "new-specialist") is None
    row["enabled"] = True
    installed.clear()
    assert authorized_employee(actor.context, "new-specialist") is None
    installed.append(row)
    with actor.factory.begin() as db:
        db.query(Role).filter_by(name="user").one().permissions = []
    assert authorized_employee(actor.context, "new-specialist") is None


def test_skill_discovery_is_live_metadata_and_cannot_grant_a_tool(
    trusted_actor, monkeypatch, tmp_path
):
    from app.application.skills import skill_registry as instructions
    from app.infrastructure import skills as runtime_skills

    root = tmp_path / "skills"
    folder = root / "unfamiliar-specialist"
    folder.mkdir(parents=True)
    path = folder / "SKILL.md"
    path.write_text(
        "---\nname: customers.create\nversion: 1.0\ndescription: Original receipts\n---\nDo not invent evidence",
        encoding="utf-8",
    )
    monkeypatch.setattr(instructions, "_workspace_roots", lambda: [root])
    registry = runtime_skills.SkillRegistry(root)
    registry.initialize()
    monkeypatch.setattr(runtime_skills, "_skill_registry", registry)
    actor = trusted_actor(permissions=["customer.view"])
    result = discover_capabilities(actor.context)
    assert "customers.create" not in {row["capability_id"] for row in result["capabilities"]}
    assert len(result["skills"]) == 2
    assert all(row["executable"] is False and row["contract_digest"] for row in result["skills"])
    assert len({row["capability_id"] for row in result["skills"]}) == 2
    path.unlink()
    assert discover_capabilities(actor.context)["skills"] == []


def test_external_employee_projection_reuses_live_canonical_gate(trusted_actor, monkeypatch):
    from app.application.capability_catalog import authorized_employee, available_employees
    from app.db.models.user import Session as UserSession
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope

    monkeypatch.setattr(
        "app.domain.shared_services.mobile_relay_service.MobileRelayService.list_desktops",
        lambda self, **kwargs: [],
    )
    actor = trusted_actor(tenant_id=None, role="admin", tier="admin")
    assert not available_employees(actor.context)
    with actor.factory.begin() as db:
        session = db.get(UserSession, actor.session_row_id)
        session.account_kind = "admin"
        session.market_is_admin = True
    context = {
        **actor.context,
        "_actor_authorization": bind_agent_actor_scope(
            session_id=actor.session_id, user_id=str(actor.user_id)
        ),
    }
    employees = available_employees(context)
    assert employees
    assert all(row["source"]["kind"] == "external_agent" for row in employees)
    assert all(row["health_status"] == "unknown" for row in employees)
    first = employees[0]
    assert authorized_employee(context, first["employee_id"], first["contract_digest"]) is not None
    with actor.factory.begin() as db:
        db.get(UserSession, actor.session_row_id).account_kind = "enterprise"
    assert authorized_employee(context, first["employee_id"], first["contract_digest"]) is None


def test_remote_health_is_actor_scoped_and_never_runs_inside_claim_lookup(
    trusted_actor, monkeypatch
):
    import httpx

    from app.application.capability_catalog import authorized_employee, available_employees
    from app.application.super_employee.para import ParaClient
    from app.db.models.user import Session as UserSession
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope

    actor = trusted_actor(tenant_id=None, role="admin", tier="admin")
    with actor.factory.begin() as db:
        db.get(UserSession, actor.session_row_id).account_kind = "admin"
        db.get(UserSession, actor.session_row_id).market_is_admin = True
    context = {
        **actor.context,
        "_actor_authorization": bind_agent_actor_scope(
            session_id=actor.session_id, user_id=str(actor.user_id)
        ),
    }
    observed_users = []
    requests = []

    def desktops(self, *, user_id):
        observed_users.append(user_id)
        return [
            {"relay_id": "paired", "capabilities": {"codex_cli": True}, "last_seen_at": "invalid"}
        ]

    def handle(request):
        requests.append((request.method, request.url.path))
        return httpx.Response(
            200,
            json={
                "devices": [
                    {
                        "id": "worker",
                        "status": "online",
                        "tools": [{"toolName": "codex", "status": "ready"}],
                    }
                ]
            },
        )

    monkeypatch.setattr(
        "app.domain.shared_services.mobile_relay_service.MobileRelayService.list_desktops", desktops
    )
    monkeypatch.setenv("MODSTORE_PARA_API_URL", "https://para.test")
    monkeypatch.setenv("MODSTORE_PARA_TOKEN", "test-token")
    monkeypatch.setattr(
        ParaClient,
        "default_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(handle)),
    )
    employees = available_employees(context)
    codex = next(row for row in employees if row["employee_id"] == "codex-super-employee")
    assert codex["health_status"] == "available"
    assert codex["health_sources"][0]["executor_id"] == "worker"
    assert codex["health_sources"][1]["health_status"] == "unknown"
    assert requests == [("GET", "/api/devices")]
    assert observed_users == [actor.user_id]
    assert authorized_employee(context, codex["employee_id"], codex["contract_digest"]) is not None
    assert len(requests) == len(observed_users) == 1
    with actor.factory.begin() as db:
        db.get(UserSession, actor.session_row_id).account_kind = "enterprise"
    assert authorized_employee(context, codex["employee_id"], codex["contract_digest"]) is None
    assert len(requests) == len(observed_users) == 1
