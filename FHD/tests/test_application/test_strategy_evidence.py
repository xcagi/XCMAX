"""Candidate evidence retains real SQL/native ownership without dispatch or accounting."""

from __future__ import annotations

import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.strategy_assessment import assess_candidate
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.workflow.workflow_types import WorkflowNode
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.strategy_evidence import (
    collect_strategy_evidence,
    review_strategy_previews,
    strategy_resource_facts,
)
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_workbook_runtime import workbook_runtime as workbook_runtime
from tests.test_application.test_agent_user_decision_pause import (
    _approve_and_execute,
)
from tests.test_application.test_agent_user_decision_pause import native_preview as native_preview
from tests.test_application.test_strategy_assessment import _fixture
from tests.test_application.test_xiaox_tools import _bind_goal, _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _read_probe(setup, monkeypatch):
    calls = []

    import app.application.facades.tools_facade as tools_facade

    original = tools_facade.execute_registered_workflow_tool

    def dispatch(tool, action, params):
        calls.append((tool, action))
        # Keep the official customers port; fabricated rows cannot pass
        # independent business readback and should not be marked verified.
        return original(tool, action, params)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    receipt = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "probe",
            "tool_id": "customers",
            "action": "query",
            "params": {},
        },
    )
    assert receipt["verified"] is True
    return setup.store.repository.get(receipt["run_id"]), calls


def test_parent_probe_is_real_contract_observation_and_never_reexecuted(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, calls = _read_probe(setup, monkeypatch)
    parent_before = setup.store.repository.get(setup.run.run_id).to_dict()
    child_before = copy.deepcopy(child.to_dict())
    evidence = collect_strategy_evidence(setup.bridge, setup.grant.binding, ["probe"])
    assert evidence[0]["child_run_id"] == child.run_id
    assert evidence[0]["verification_level"] == "independent_readback"
    assert evidence[0]["business_effect_verified"] is False
    assert evidence[0]["proves_candidate_execution"] is False
    assert collect_strategy_evidence(setup.bridge, setup.grant.binding, ["probe"]) == evidence
    assert setup.store.repository.get(setup.run.run_id).to_dict() == parent_before
    assert setup.store.repository.get(child.run_id).to_dict() == child_before
    assert calls == [("customers", "query")]


@pytest.mark.parametrize(
    "change", ["output", "report", "owner", "tenant", "parent", "unknown", "revision"]
)
def test_original_probe_tamper_and_scope_changes_are_rejected(bridge_setup, monkeypatch, change):
    setup = bridge_setup
    child, calls = _read_probe(setup, monkeypatch)
    if change == "output":
        child.tool_calls[0].output["data"] = [{"unit_name": "changed"}]
    elif change == "report":
        child.tool_calls[0].metadata["verification"]["code"] = "forged"
    elif change == "owner":
        child.user_id = "another-owner"
    elif change == "tenant":
        child.metadata["runtime_context"]["tenant_id"] = "999999"
    elif change == "parent":
        child.metadata["runtime_context"]["parent_run_id"] = "another-parent"
    elif change == "unknown":
        child.tool_calls[0].output["execution"] = {"outcome": "unknown"}
    else:
        child.metadata["plan_revision"] = {"version": 1}
    # SQL already forbids rewriting verified outputs and identities. Exercise
    # the reader's independent defense against a corrupted source snapshot too.
    original_get = setup.store.repository.get
    monkeypatch.setattr(
        setup.store.repository,
        "get",
        lambda run_id: copy.deepcopy(child) if run_id == child.run_id else original_get(run_id),
    )
    with pytest.raises(XiaoxBindingError):
        collect_strategy_evidence(setup.bridge, setup.grant.binding, ["probe"])
    assert calls == [("customers", "query")]


@pytest.mark.parametrize("identities", [["foreign"], ["probe", "probe"], [""]])
def test_probe_ids_cannot_import_foreign_or_duplicate_receipts(bridge_setup, identities):
    with pytest.raises(XiaoxBindingError, match="探查"):
        collect_strategy_evidence(bridge_setup.bridge, bridge_setup.grant.binding, identities)


def test_current_write_contract_cannot_be_relabelled_as_probe(bridge_setup, monkeypatch):
    setup = bridge_setup
    _read_probe(setup, monkeypatch)
    spec = get_tool_action_spec("customers", "query")
    monkeypatch.setattr(
        setup.bridge, "authorized_action_spec", lambda *_: replace(spec, read_only=False)
    )
    with pytest.raises(XiaoxBindingError) as rejected:
        collect_strategy_evidence(setup.bridge, setup.grant.binding, ["probe"])
    assert rejected.value.code == "strategy_evidence_not_read_only"


def test_native_preview_reopens_owned_manifest_and_rejects_later_execution(
    trusted_actor,
    native_preview,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    actor = trusted_actor(permissions=["elt.execute"])
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    parent = AgentRun(str(actor.user_id), "review original upload", status="running")
    parent.metadata["runtime_context"] = actor.context
    _bind_goal(parent)
    repository.save(parent)
    store = XiaoxBindingStore(repository)
    grant = store.create(parent.run_id)
    bridge = XiaoxToolBridge(
        store,
        AgentOrchestrator(
            repository=repository,
            tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
        ),
    )
    output = native_preview(actor, executable=True)
    dispatched = []

    def dispatch(tool, action, params):
        dispatched.append((tool, action))
        return copy.deepcopy(output)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    pending = _invoke(
        bridge,
        grant.mcp_token,
        "execute_action",
        {
            "call_id": "preview",
            "tool_id": "elt_import",
            "action": "preview",
            "params": {"file_path": "宗南.xlsx", "valid_rows_only": True},
        },
    )
    child = repository.get(pending["run_id"])
    if child.status == "waiting_user":
        child = _approve_and_execute(bridge.orchestrator, child, actor)
    assert child.status == "completed", child.to_dict()
    receipt = bridge.invoke(grant.mcp_token, "task_evidence", {"call_id": "preview"})
    assert receipt["verified"] is True, receipt
    evidence = collect_strategy_evidence(bridge, grant.binding, ["preview"])
    assert evidence[0]["verification_level"] == "native_preview"
    assert evidence[0]["scope"] == "preview_only"
    from app.db.models.elt import EltRun
    from app.infrastructure.tenant_scope import tenant_scope

    with tenant_scope(actor.tenant_id), actor.factory.begin() as db:
        native = db.get(EltRun, output["data"]["run_id"])
        native.executed_rows = 1
    with pytest.raises(XiaoxBindingError) as rejected:
        collect_strategy_evidence(bridge, grant.binding, ["preview"])
    assert rejected.value.code == "strategy_preview_unverified"
    assert dispatched == [("elt_import", "preview")]


def test_owned_workbook_preview_uses_real_in_memory_writer_without_publishing(workbook_runtime):
    state = workbook_runtime
    before = state.repository.get(state.parent.run_id).to_dict()
    source_before = state.workspace_copy.read_bytes()
    node = WorkflowNode("candidate", "employee", "execute", copy.deepcopy(state.params))
    spec = state.bridge.authorized_action_spec(
        state.grant.binding,
        {
            "tool_id": node.tool_id,
            "action": node.action,
            "params": node.params,
        },
    )
    evidence = review_strategy_previews(
        state.bridge,
        state.grant.binding,
        SimpleNamespace(nodes=[node]),
        {node.node_id: spec},
    )
    assert evidence[0]["verification_level"] == "native_static_review"
    assert evidence[0]["change_count"] > 0
    assert evidence[0]["review"]["requires_manual_approval"] is True
    assert evidence[0]["proves_candidate_execution"] is False
    assert state.repository.get(state.parent.run_id).to_dict() == before
    assert state.workspace_copy.read_bytes() == source_before
    assert (
        review_strategy_previews(
            state.bridge,
            state.grant.binding,
            SimpleNamespace(nodes=[node]),
            {node.node_id: spec},
        )
        == evidence
    )


def test_resource_snapshot_never_starts_or_reserves_workers(bridge_setup, monkeypatch):
    from app.application.agent_orchestrator import task_dispatcher
    from app.utils.resilience import rate_limiter

    monkeypatch.setattr(task_dispatcher, "_dispatcher", None)
    monkeypatch.setattr(
        task_dispatcher, "get_agent_task_dispatcher", lambda: pytest.fail("must not initialize")
    )
    monkeypatch.setattr(rate_limiter, "_tool_inflight", 2)
    monkeypatch.setattr(
        rate_limiter, "_tool_inflight_by_tenant", {str(bridge_setup.actor.tenant_id): 1}
    )
    result = strategy_resource_facts(bridge_setup.grant.binding)
    assert result["dispatcher"]["status"] == "unknown"
    assert result["tool_slots"]["global_active"] == 2
    assert result["reservation_created"] is False
    assert task_dispatcher._dispatcher is None
    monkeypatch.setattr(
        task_dispatcher,
        "_dispatcher",
        SimpleNamespace(
            snapshot=lambda: {
                "running": True,
                "max_workers": 4,
                "active_count": 2,
            }
        ),
    )
    result = strategy_resource_facts(bridge_setup.grant.binding)
    run, revision, graph, specs = _fixture()
    run.metadata["runtime_context"]["tenant_id"] = str(bridge_setup.actor.tenant_id)
    assessment = assess_candidate(run, revision, graph, specs, [], resource_facts=result)
    resources = assessment["resource_feasibility"]
    assert resources["status"] == "observed"
    assert resources["observed_admission"] == "available_now"
    assert resources["schedule_guaranteed"] is False
    assert resources["solver_executed"] is False
    assert rate_limiter._tool_inflight == 2
