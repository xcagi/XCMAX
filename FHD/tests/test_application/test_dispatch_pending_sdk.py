"""Original worker/tool receipts keep a queued SDK child waiting without replay."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.application import capability_catalog
from app.application.agent_orchestrator import run_repository, task_execution_repository
from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.dispatch_batch import submit_dispatch_batch
from app.application.agent_orchestrator.result_verification import pending_execution_receipt
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.verification_cognition import (
    dispatch_pending_receipt,
    normalize_tool_execution_result,
)
from app.application.agent_orchestrator.verification_recovery import (
    reconcile_pending_verifications,
    verification_report,
)
from app.application.agent_runtime import gateway
from app.application.facades import tools_facade
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from app.infrastructure.xiaox.policy import ModelRoute, RuntimeSettings
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_employee_dispatch_admission import _batch_assignments


@pytest.fixture
def pending_sdk(trusted_actor, local_tools, monkeypatch, tmp_path, request):
    runtime = (
        request.getfixturevalue("dynamic_chat_runtime")
        if getattr(request, "param", "") == "business"
        else None
    )
    actor = runtime.actor if runtime else trusted_actor(role="admin")
    runs = (
        runtime.repository
        if runtime
        else SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    )
    queue = (
        runtime.queue
        if runtime
        else SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    )
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(gateway, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_execution_repository, "get_task_execution_repository", lambda: queue)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_dispatcher.notify_agent_task_dispatcher",
        lambda: None,
    )
    employee_id = "dispatch-test-employee"
    mods = tmp_path / "mods"
    pack = mods / "_employees" / employee_id
    pack.mkdir(parents=True)
    (pack / "manifest.json").write_text(
        json.dumps(
            {
                "id": employee_id,
                "name": "Dispatch evidence reader",
                "version": "1.0",
                "artifact": "employee_pack",
                "scope": "global",
                "employee_config_v2": {
                    "risk_level": "low",
                    "tools": ["customers.query"] if runtime else [],
                    "actions": {"handlers": ["agent"]},
                    "cognition": {"agent": {"system_prompt": "Read the assigned evidence"}},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XCAGI_MODS_ROOT", str(mods))
    monkeypatch.setattr(
        capability_catalog,
        "authorized_employee",
        lambda context, identifier, **kwargs: {
            "employee_id": identifier,
            "contract_digest": "digest-v1",
            "version": "1.0",
            "limits": {"max_concurrency": 1},
        },
    )
    # The initial request is deferred. No model call or synthetic successful
    # business result is needed to exercise real EmployeeAgent and SQL admission.
    settings = (
        runtime.settings
        if runtime
        else RuntimeSettings(
            engine="xiaox",
            route=ModelRoute(
                base_url="http://127.0.0.1:19112/v1",
                model="test-fixture-model",
                provider_id="fixture",
                upstream_vendor="test-fixture",
                context_window=32000,
                max_output_tokens=4000,
            ),
            runtime_root=tmp_path / "runtime",
        )
    )
    monkeypatch.setattr(gateway, "runtime_settings", lambda: settings)
    observed = []
    execute = tools_facade.execute_registered_workflow_tool

    def record(tool_id, action, params):
        result = execute(tool_id, action, params)
        if (tool_id, action) == ("employee", "execute"):
            observed.append((copy.deepcopy(result), copy.deepcopy(params["_runtime_context"])))
        return result

    monkeypatch.setattr(tools_facade, "execute_registered_workflow_tool", record)
    rows = _batch_assignments()[: 2 if runtime else 1]
    budget = 196 if runtime else 12
    for row in rows:
        row["employee_id"] = row["dispatch_contract"]["employee_id"] = employee_id
        row["dispatch_contract"]["requirements"]["estimated_cost_units"] = 96 if runtime else 10
        row["dispatch_contract"]["parent_budget_limit_units"] = budget
    if runtime:
        from app.application.group_chat.dispatch_learning import seal_dispatch_selection

        rows[1]["dispatch_contract"]["requirements"]["depends_on"] = ["analyst"]
        selection = seal_dispatch_selection(
            {
                "tasks": {
                    key: {
                        "candidates": [
                            {
                                "employee_id": employee_id,
                                "excluded_reasons": [],
                                "components": {
                                    "match": 1.0,
                                    "verified_quality": 0.5,
                                    "capacity": 1.0,
                                    "efficiency": 0.5,
                                },
                            }
                        ]
                    }
                    for key in ("analyst", "reviewer")
                },
                "assignments": dict.fromkeys(("analyst", "reviewer"), employee_id),
            }
        )
        for row in rows:
            row["dispatch_selection"] = selection
    batch = submit_dispatch_batch(
        runtime_context={**actor.context, "ai_cost_budget_units": budget},
        task="Review both independent sources",
        work_order_id=f"real-sdk-pending-{actor.session_id}",
        assignments=rows,
    )
    wrapper_id = batch["child_run_ids"]["analyst"]
    dispatcher = AgentTaskDispatcher(run_repository=runs, execution_repository=queue)
    claim = queue.claim("before-approval", lease_seconds=60, run_id=wrapper_id)
    assert claim is not None
    dispatcher._execute_claim(claim, "before-approval")
    wrapper = runs.get(wrapper_id)
    assert wrapper.status == "waiting_user" and not wrapper.tool_calls
    grant = issue_approval_grant(wrapper, principal_id=str(actor.user_id))["grant"]
    approve_and_enqueue(
        runs,
        queue,
        run_id=wrapper_id,
        token=grant,
        principal_id=str(actor.user_id),
        runtime_context={},
        authenticated_actor_binding=actor.context["_actor_authorization"],
        authenticated_binding=actor.context.get("_mod_authorization"),
    )
    claim = queue.claim("admitted-employee", lease_seconds=60, run_id=wrapper_id)
    assert claim is not None
    dispatcher._execute_claim(claim, "admitted-employee")
    wrapper = runs.get(wrapper_id)
    assert len(observed) == 1, (wrapper.status, wrapper.error, wrapper.final_output)
    raw, context = observed[0]
    return SimpleNamespace(
        actor=actor,
        runs=runs,
        queue=queue,
        wrapper=wrapper,
        batch=batch,
        raw=raw,
        context=context,
        observed=observed,
        runtime=runtime,
    )


def test_real_worker_keeps_original_sdk_receipt_pending_and_starts_child(pending_sdk):
    state = pending_sdk
    wrapper = state.wrapper
    assert wrapper.status == "blocked", wrapper.to_dict()
    assert wrapper.metadata["recovery"]["state"] == "result_pending"
    assert not wrapper.metadata.get("non_retryable")
    assert len(wrapper.tool_calls) == 1
    step, call = wrapper.steps[0], wrapper.tool_calls[0]
    assert step.status == call.status == "completed", call.to_dict()
    assert call.output["success"] is False
    assert call.metadata["execution_status"] == "accepted"
    assert pending_execution_receipt(call.output)
    assert dispatch_pending_receipt(call.output, step=step, context=state.context)
    assert verification_report(wrapper)["accepted"] is False
    for _ in range(2):
        assert normalize_tool_execution_result(step, call.output, state.context) == call.output
    child_id = call.output["_dispatch_pending_receipt"]["child_run_id"]
    child = state.runs.get(child_id)
    assert child.status == state.queue.get(child_id).state == "queued"
    assert child.metadata["parent_budget_reservation"]["parent_run_id"] == wrapper.run_id
    original_cost = wrapper.metadata["ai_cost_units_total"]
    assert reconcile_pending_verifications(repository=state.runs, now=1000) >= 1
    waiting = state.runs.get(wrapper.run_id)
    assert waiting.status == "blocked" and len(waiting.tool_calls) == 1
    assert waiting.tool_calls[0].output == call.output
    assert waiting.metadata["ai_cost_units_total"] == original_cost
    assert len(state.observed) == 1
    child_claim = state.queue.claim("sdk-child", lease_seconds=60, run_id=child_id)
    assert child_claim is not None
    store = XiaoxBindingStore(state.runs)
    grant = store.create(child_id)
    assert (
        store.check_current(child_id, generation=grant.binding.metadata["generation"]).run.run_id
        == child_id
    )


@pytest.mark.parametrize("fault", ["copy_call", "copy_scope", "unknown", "tamper"])
def test_pending_proof_never_launders_another_call_or_unknown_result(pending_sdk, fault):
    state = pending_sdk
    output = copy.deepcopy(state.wrapper.tool_calls[0].output)
    context = copy.deepcopy(state.context)
    if fault == "copy_call":
        context["call_id"] = "different-original-call"
    elif fault == "copy_scope":
        context["tenant_id"] = 991
    elif fault == "unknown":
        output.update(outcome="unknown", reconciliation_required=True)
    else:
        output["business_completed"] = True
    normalized = normalize_tool_execution_result(state.wrapper.steps[0], output, context)
    assert normalized["success"] is False
    assert not pending_execution_receipt(normalized)
    assert not dispatch_pending_receipt(normalized)


def test_arbitrary_queued_ok_false_has_no_admission_proof(pending_sdk):
    state = pending_sdk
    # The original call is now completed; a producer cannot mint a fresh receipt
    # from an unsigned same-looking queued result after execution has returned.
    normalized = normalize_tool_execution_result(state.wrapper.steps[0], state.raw, state.context)
    assert normalized["success"] is False
    assert normalized["outcome"] == "unknown"
    assert not pending_execution_receipt(normalized)


@pytest.mark.parametrize("pending_sdk", ["business"], indirect=True)
def test_independently_finished_sdk_releases_dependency_and_teaches_original_employee(
    pending_sdk, monkeypatch
):
    from app.application.agent_orchestrator.run_knowledge import (
        _dispatch_outcome,
        employee_execution_metrics,
        employee_performance,
    )
    from app.application.group_chat.dispatch_learning import _observation
    from app.db.models.agent import AgentRunRecord
    from app.db.models.purchase_unit import PurchaseUnit

    state = pending_sdk
    runtime = state.runtime
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", state.actor.factory
    )
    with state.actor.factory.begin() as db:
        db.add(PurchaseUnit(unit_name="dispatch-evidence", tenant_id=state.actor.tenant_id))
    runtime.actions = [
        {
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "dispatch-evidence"},
            "call_id": "read-original-evidence",
        }
    ]
    runtime.reply = "Read the original customer evidence."
    runtime.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    call = copy.deepcopy(state.wrapper.tool_calls[0])
    child_id = call.output["_dispatch_pending_receipt"]["child_run_id"]
    successor_id = state.batch["child_run_ids"]["reviewer"]
    assert _dispatch_outcome(state.wrapper) is None
    fabricated = copy.deepcopy(state.wrapper)
    fabricated.status, fabricated.final_output = "completed", {"success": True}
    assert _dispatch_outcome(fabricated) is None
    assert state.queue.claim("premature-successor", lease_seconds=60, run_id=successor_id) is None
    child_claim = state.queue.claim("sdk-original", lease_seconds=60, run_id=child_id)
    assert child_claim is not None
    dispatcher = AgentTaskDispatcher(run_repository=state.runs, execution_repository=state.queue)
    dispatcher._execute_claim(child_claim, "sdk-original")
    child = state.runs.get(child_id)
    assert child.status == "completed", (child.status, child.error, child.final_output)
    assert len(runtime.receipts) == len(runtime.model_requests) == 1
    assert runtime.receipts[0]["verified"] is True
    reopened = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    assert reconcile_pending_verifications(repository=reopened, now=1000) >= 1
    resumed = reopened.get(state.wrapper.run_id)
    assert resumed.status == "queued", (resumed.status, resumed.error, resumed.final_output)
    claim = state.queue.claim("finalize-wrapper", lease_seconds=60, run_id=resumed.run_id)
    assert claim is not None
    dispatcher._execute_claim(claim, "finalize-wrapper")
    finished = reopened.get(resumed.run_id)
    assert finished.status == "completed", (finished.status, finished.error, finished.final_output)
    assert finished.tool_calls[0].call_id == call.call_id
    assert finished.tool_calls[0].output == call.output
    assert len(state.observed) == 1, "Independent recovery must not rerun employee.execute"
    assert _dispatch_outcome(finished) is True
    scope = {"user_id": finished.user_id, "tenant_id": str(state.actor.tenant_id), "mod_id": ""}
    employee = finished.metadata["dispatch_decision"]["employee_id"]
    metrics = employee_performance(reopened, **scope, candidate_ids={employee})[employee]
    assert metrics["verified_successes"] == 1
    assert finished.run_id in metrics["evidence_run_ids"]
    observation = _observation(finished, scope, reopened)
    assert observation["success"] is True
    assert (
        metrics["cost_units"]
        == observation["cost_units"]
        == finished.metadata["ai_cost_units_total"]
    )
    assert (
        metrics["cost_units"]
        == call.cost_units + child.metadata["parent_budget_reservation"]["accounted_units"]
    )
    assert (
        metrics["duration_ms"]
        == observation["duration_ms"]
        == call.duration_ms + child.metadata["xiaox_runtime"]["active_seconds"] * 1000
    )
    assert (
        state.queue.claim("verified-successor", lease_seconds=60, run_id=successor_id) is not None
    )
    for fault in ("unknown", "report", "call", "malformed_check"):
        changed = copy.deepcopy(finished)
        if fault == "unknown":
            changed.final_output.update(outcome="unknown", reconciliation_required=True)
        elif fault == "report":
            changed.tool_calls[0].metadata["verification"]["accepted"] = False
        elif fault == "call":
            changed.tool_calls[0].output["success"] = True
        else:
            changed.tool_calls[0].metadata["verification"]["checks"].append("corrupt_sql_record")
        assert _dispatch_outcome(changed) is None
    assert reconcile_pending_verifications(repository=reopened, now=1011) >= 0
    restarted = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    again = employee_performance(restarted, **scope, candidate_ids={employee})[employee]
    assert (again["cost_units"], again["duration_ms"]) == (
        metrics["cost_units"],
        metrics["duration_ms"],
    )
    assert _observation(restarted.get(finished.run_id), scope, restarted) == observation
    with state.actor.factory() as db:
        original_json = db.get(AgentRunRecord, child_id).payload_json
    try:
        for fault in (
            "held",
            "scope",
            "amount",
            "model_unknown",
            "shape",
            "child_run_shape",
            "model_state_shape",
            "missing_time",
            "alias",
        ):
            damaged = json.loads(original_json)
            metadata = damaged["metadata"]
            runtime_metadata = metadata["xiaox_runtime"]
            if fault == "held":
                metadata["parent_budget_reservation"]["state"] = "held"
            elif fault == "scope":
                metadata["runtime_context"]["tenant_id"] = "another-tenant"
            elif fault == "amount":
                metadata["parent_budget_reservation"]["accounted_units"] += 1
            elif fault == "model_unknown":
                next(iter(runtime_metadata["model_requests"].values()))["state"] = "unknown"
            elif fault == "shape":
                runtime_metadata["model_requests"] = ["corrupt_sql_record"]
            elif fault == "child_run_shape":
                next(iter(runtime_metadata["calls"].values()))["child_run_id"] = []
            elif fault == "model_state_shape":
                next(iter(runtime_metadata["model_requests"].values()))["state"] = {}
            elif fault == "missing_time":
                runtime_metadata.pop("active_seconds")
            else:
                runtime_metadata["calls"]["same-original-call"] = copy.deepcopy(
                    next(iter(runtime_metadata["calls"].values()))
                )
            with state.actor.factory.begin() as db:
                db.get(AgentRunRecord, child_id).payload_json = json.dumps(damaged)
            reread = employee_execution_metrics(restarted.get(finished.run_id), restarted)
            if fault == "alias":
                assert reread["cost_units"] == metrics["cost_units"]
            elif fault == "missing_time":
                assert (
                    reread["cost_units"] == metrics["cost_units"] and reread["duration_ms"] is None
                )
            else:
                assert reread["cost_units"] is reread["duration_ms"] is None
    finally:
        with state.actor.factory.begin() as db:
            db.get(AgentRunRecord, child_id).payload_json = original_json
