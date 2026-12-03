"""Version-bound final acceptance, independent readback and original SQL write fences."""

from __future__ import annotations

import copy

import pytest

from tests.fixtures.backend_ci_isolation import conversation_storage as conversation_storage
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import receipt_task as receipt_task
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


@pytest.fixture
def completed_delivery(receipt_task):
    from app.infrastructure.xiaox.receipt_projection import resume_ready_xiaox_runs

    state = receipt_task
    state.complete_child()
    assert resume_ready_xiaox_runs(repository=state.repository) == 1
    completed = state.drain(state.parent_id)
    assert completed.status == "completed", completed.final_output
    state.delivery_task_id = completed.metadata["task_context"]["task_id"]
    return state


@pytest.mark.parametrize("decision", ["accept", "reject"])
def test_explicit_delivery_decision_binds_exact_sql_result_without_replaying_business(
    completed_delivery, decision
):
    state = completed_delivery
    url = f"/api/agent/tasks/{state.delivery_task_id}/delivery"
    response = state.client.get(url)
    assert response.status_code == 200, response.text
    manifest = response.json()["data"]["manifest"]
    original = state.repository.get(state.parent_id)
    child = state.repository.get(state.child_id).to_dict()
    queue = state.queue.get(state.parent_id)
    body = {
        "decision": decision,
        "request_id": "customer-decision",
        "manifest_sha256": manifest["manifest_sha256"],
        "notes": "Please verify the address" if decision == "reject" else "",
    }
    first = state.client.post(url, json=body)
    assert first.status_code == 200, first.text
    second = state.client.post(url, json=body)
    assert second.status_code == 200, second.text
    assert first.json() == second.json()
    acceptance = first.json()["data"]["acceptance"]
    assert acceptance["decision"] == decision
    assert acceptance["repair_requested"] is (decision == "reject")
    assert acceptance["result_digest"] == manifest["result_digest"]
    current = state.repository.get(state.parent_id)
    assert current.status == "completed"
    assert current.metadata["runtime_goal_contract"] == original.metadata["runtime_goal_contract"]
    assert current.metadata["xiaox_runtime"]["calls"] == original.metadata["xiaox_runtime"]["calls"]
    assert state.repository.get(state.child_id).to_dict() == child
    assert state.queue.get(state.parent_id) == queue
    assert state.effect_count() == 1
    assert (
        sum(
            event.event_type in {"delivery.accepted", "delivery.rejected"}
            for event in current.events
        )
        == 1
    )
    assert (
        state.client.post(
            url, json={**body, "decision": "reject" if decision == "accept" else "accept"}
        ).status_code
        == 409
    )


@pytest.mark.parametrize("change", ["manifest", "goal", "output", "authority", "business_fact"])
def test_delivery_rechecks_current_goal_authority_and_business_facts(completed_delivery, change):
    from app.db.models.purchase_unit import PurchaseUnit
    from app.db.models.user import User

    state = completed_delivery
    url = f"/api/agent/tasks/{state.delivery_task_id}/delivery"
    response = state.client.get(url)
    assert response.status_code == 200, response.text
    manifest = response.json()["data"]["manifest"]
    body = {
        "decision": "accept",
        "request_id": "stale-acceptance",
        "manifest_sha256": manifest["manifest_sha256"],
    }
    if change == "manifest":
        body["manifest_sha256"] = "0" * 64
    elif change == "authority":
        with state.actor.factory.begin() as db:
            db.get(User, state.actor.user_id).is_active = False
    elif change == "business_fact":
        with state.actor.factory.begin() as db:
            db.query(PurchaseUnit).filter_by(tenant_id=state.actor.tenant_id).update(
                {"unit_name": "changed after verification"}
            )
    else:
        original = state.repository.get(state.parent_id)
        changed = copy.deepcopy(original)
        if change == "goal":
            # Repository CAS refuses to rewrite a frozen goal contract.
            # Inject the diverged payload at SQL level so delivery can still
            # recheck the stored contract without weakening that guard.
            import json

            from app.db.models.agent import AgentRunRecord

            with state.actor.factory.begin() as db:
                record = db.get(AgentRunRecord, state.parent_id)
                payload = json.loads(record.payload_json)
                payload["metadata"]["runtime_goal_contract"]["request"]["message"] = "Another goal"
                record.payload_json = json.dumps(payload, ensure_ascii=False)
        else:
            changed.final_output["xiaox_result"]["output"] = "Another output"
            assert state.repository.save_if_unchanged(changed, original)
    rejected = state.client.post(url, json=body)
    assert rejected.status_code in {401, 403, 409}, rejected.text
    assert not state.repository.get(state.parent_id).metadata.get("delivery_acceptances")
    assert state.effect_count() == 1


@pytest.mark.parametrize("change", ["child", "task_attempt"])
def test_delivery_cas_rejects_changed_child_or_active_attempt(
    completed_delivery, monkeypatch, change
):
    from app.application.ai_chat import queued_chat_delivery as delivery
    from app.db.models.agent import AgentTaskRecord
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    state = completed_delivery
    run = state.repository.get(state.parent_id)
    manifest = delivery.delivery_acceptance(state.repository, run)["manifest"]
    build = delivery._delivery_manifest

    def changed_after_read(repository, observed):
        result = build(repository, observed)
        if change == "child":
            before = repository.get(state.child_id)
            after = copy.deepcopy(before)
            after.add_event("test.concurrent.source", "Source version changed during acceptance")
            assert repository.save_if_unchanged(after, before)
        else:
            with state.actor.factory.begin() as db:
                db.query(AgentTaskRecord).filter_by(task_id=state.delivery_task_id).update(
                    {"attempt": 2}
                )
        return result

    monkeypatch.setattr(delivery, "_delivery_manifest", changed_after_read)
    with pytest.raises(XiaoxBindingError, match="原成果已变化|原任务执行代次已变化"):
        delivery.decide_delivery(
            state.repository,
            run,
            context=state.actor.context,
            decision="accept",
            request_id="raced",
            manifest_sha256=manifest["manifest_sha256"],
        )
    assert not state.repository.get(state.parent_id).metadata.get("delivery_acceptances")


def test_late_ordinary_save_preserves_exact_delivery_decision(completed_delivery):
    state = completed_delivery
    stale = state.repository.get(state.parent_id)
    url = f"/api/agent/tasks/{state.delivery_task_id}/delivery"
    manifest = state.client.get(url).json()["data"]["manifest"]
    response = state.client.post(
        url,
        json={
            "decision": "accept",
            "request_id": "before-late-save",
            "manifest_sha256": manifest["manifest_sha256"],
        },
    )
    assert response.status_code == 200, response.text
    acceptance = response.json()["data"]["acceptance"]
    stale.metadata["delivery_acceptances"] = {"0" * 64: {"decision": "accept"}}
    state.repository.save(stale)
    assert state.repository.get(state.parent_id).metadata["delivery_acceptances"] == {
        manifest["manifest_sha256"]: acceptance
    }
    assert state.client.get(url).json()["data"]["acceptance"] == acceptance


def test_delivery_keeps_reviewed_goal_response_when_host_replaces_visible_reply(completed_delivery):
    from app.domain.task_lifecycle.agent_runtime_results import (
        classification_metadata,
        classify_runtime_result,
    )

    state = completed_delivery
    before = state.repository.get(state.parent_id)
    revised = copy.deepcopy(before)
    result = revised.final_output["xiaox_result"]
    rows = [
        {"call_id": identity, **call}
        for identity, call in revised.metadata["xiaox_runtime"]["calls"].items()
    ]
    assert (
        classify_runtime_result(
            result, rows, classification_metadata(revised), "business", "failed"
        )
        == "completed"
    )
    assert result["goal_response"] != result["output"]
    assert (
        revised.metadata["runtime_goal_verification"]
        == before.metadata["runtime_goal_verification"]
    )
    assert state.repository.save_if_unchanged(revised, before)
    url = f"/api/agent/tasks/{state.delivery_task_id}/delivery"
    response = state.client.get(url)
    assert response.status_code == 200, response.text
    response = state.client.post(
        url,
        json={
            "decision": "accept",
            "request_id": "host-visible-reply",
            "manifest_sha256": response.json()["data"]["manifest"]["manifest_sha256"],
        },
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "change", ["legacy", "current", "tree_changed", "unverified_leaf", "stale_report"]
)
def test_delivery_rechecks_current_hierarchy_before_accepting_completed_result(
    completed_delivery, change
):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.domain.task_lifecycle.agent_runtime_contract import (
        canonical_digest,
        goal_answers,
        goal_report_coverage,
    )
    from app.domain.task_lifecycle.hierarchy import (
        HierarchyRevision,
        hierarchy_snapshot,
        revise_hierarchy,
    )
    from app.domain.task_lifecycle.replanning import record_replanning_decision

    state = completed_delivery

    def save_tree(*, append_unfinished=False, refresh_report=True):
        before = state.repository.get(state.parent_id)
        updated = copy.deepcopy(before)
        native = updated.metadata["xiaox_runtime"]
        calls = native["calls"]
        call = next(iter(calls.values()))
        spec = get_tool_action_spec(call["tool_id"], call["action"])
        contract = updated.metadata["runtime_goal_contract"]
        prior = updated.metadata.get("runtime_hierarchy")
        proposal = {
            "expected_version": prior["version"] if prior else 0,
            "reason": "Bind the completed SQL receipt to the original delivery goal",
            "strategy": "direct",
            "nodes": [
                {
                    "node_id": "delivered",
                    "goal": "创建并独立核对原客户",
                    "kind": "atomic",
                    "covers": ["original"],
                    "capability": {
                        "tool_id": call["tool_id"],
                        "action": call["action"],
                        "schema_digest": spec.schema_digest,
                    },
                }
            ],
        }
        if append_unfinished:
            proposal["nodes"].append(
                {
                    "node_id": "remaining",
                    "goal": "核对另一条件",
                    "kind": "composite",
                    "covers": ["original"],
                }
            )
        proposal = HierarchyRevision.model_validate(proposal).model_dump(mode="json")
        plan = revise_hierarchy(
            prior,
            proposal,
            original_goal=contract["request"]["text"],
            calls=calls,
            allowed_actions=native.get("allowed_actions"),
            budget_units=updated.metadata.get("ai_cost_budget_units"),
        )
        plan.update(
            owner_run_id=updated.run_id,
            root_run_id=updated.metadata["task_context"].get("root_run_id") or updated.run_id,
            goal_contract_digest=contract["digest"],
        )
        updated.metadata["runtime_hierarchy"] = plan
        event = updated.add_event(
            "runtime.hierarchy.revised",
            data={
                "version": plan["version"],
                "proposal": proposal,
                "previous_digest": canonical_digest(prior),
                "plan_digest": canonical_digest(plan),
            },
        )
        record_replanning_decision(updated, prior, plan, proposal, event)
        if prior is None:
            for row in calls.values():
                row.update(goal_node_id="delivered", hierarchy_plan_version=plan["version"])
        if refresh_report:
            report = updated.metadata["runtime_goal_verification"]
            report["hierarchy_digest"] = hierarchy_snapshot(plan, calls)["hierarchy_digest"]
            report["report_digest"] = canonical_digest(
                {key: value for key, value in report.items() if key != "report_digest"}
            )
        assert state.repository.save_if_unchanged(updated, before)

    if change != "legacy":
        save_tree()
    url = f"/api/agent/tasks/{state.delivery_task_id}/delivery"
    response = state.client.get(url)
    assert response.status_code == 200, response.text
    manifest = response.json()["data"]["manifest"]
    if change in {"tree_changed", "unverified_leaf"}:
        save_tree(append_unfinished=True, refresh_report=change == "unverified_leaf")
    elif change == "stale_report":
        before = state.repository.get(state.parent_id)
        updated = copy.deepcopy(before)
        report = updated.metadata["runtime_goal_verification"]
        report["hierarchy_digest"] = "0" * 64
        report["report_digest"] = canonical_digest(
            {key: value for key, value in report.items() if key != "report_digest"}
        )
        assert state.repository.save_if_unchanged(updated, before)
    current = state.repository.get(state.parent_id)
    rows = [
        {"call_id": key, **row} for key, row in current.metadata["xiaox_runtime"]["calls"].items()
    ]
    result = current.final_output["xiaox_result"]
    # The old goal-only consumer accepts every case. The tree gate must reject
    # an old completed projection even when its report digest is internally valid.
    assert goal_report_coverage(
        current.metadata["runtime_goal_contract"],
        rows,
        str(result.get("goal_response", result.get("output")) or ""),
        goal_answers(current),
        current.metadata["runtime_goal_verification"],
    )["completed"]
    expected = 200 if change in {"legacy", "current"} else 409
    observed = state.client.get(url)
    assert observed.status_code == expected, observed.text
    decided = state.client.post(
        url,
        json={
            "decision": "accept",
            "request_id": "hierarchy-decision",
            "manifest_sha256": manifest["manifest_sha256"],
        },
    )
    assert decided.status_code == expected, decided.text
    if expected == 409:
        assert observed.json()["code"] == decided.json()["code"] == "delivery_not_ready"
    assert bool(state.repository.get(state.parent_id).metadata.get("delivery_acceptances")) is (
        expected == 200
    )
    assert state.effect_count() == 1


@pytest.fixture
def nested_delivery(receipt_task, request, monkeypatch, tmp_path):
    """Three descendant levels use real read ports and only child_results links."""
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.run_audit_scope import attach_child_result
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.db.models.purchase_unit import PurchaseUnit
    from app.domain.shared_services.tools_workflow_erp import _registered_router_customers
    from app.infrastructure.tenant_scope import tenant_scope
    from app.infrastructure.xiaox.receipt_projection import resume_ready_xiaox_runs

    state = receipt_task
    monkeypatch.setattr(
        "app.application.agent_orchestrator.artifact_files.get_app_data_dir", lambda: str(tmp_path)
    )
    state.complete_child()
    with state.actor.factory.begin() as db:
        record = PurchaseUnit(unit_name="Descendant-only fact", tenant_id=state.actor.tenant_id)
        db.add(record)
        db.flush()
        state.nested_record_id = record.id
    parent_id = state.child_id
    state.descendant_ids = []
    for index in range(2):
        parent = state.repository.get(parent_id)
        context = {**state.actor.context, "parent_run_id": parent_id}
        step = AgentStep(
            node_id=f"read-{index}",
            tool_id="customers",
            action="query",
            params={"keyword": "Descendant-only"},
            attempt_count=1,
        )
        is_file = index == 1 and getattr(request, "param", "") == "file"
        if is_file:
            step.tool_id, step.action = "excel_analysis", "export"
            step.params = {
                "file_path": "descendant.csv",
                "rows": [{"customer": "Descendant-only fact", "quantity": 3}],
            }
        call = ToolCall(
            step.step_id,
            step.node_id,
            step.tool_id,
            step.action,
            params=copy.deepcopy(step.params),
            metadata={"attempt_count": 1},
        )
        child = AgentRun(
            user_id=str(state.actor.user_id),
            message="Read the descendant's original customer fact",
            status="completed",
            steps=[step],
            tool_calls=[call],
            metadata={"runtime_context": context},
        )
        if index == 1 and getattr(request, "param", "") == "confirmation":
            from app.application.agent_orchestrator.clarification import apply_plan_confirmation
            from app.application.agent_orchestrator.task_context import task_context_of

            parent_task = task_context_of(parent)
            context.update(
                parent_task_id=parent_task["task_id"], root_run_id=parent_task["root_run_id"]
            )
            child.metadata["runtime_context"] = context
            question = AgentStep(
                node_id="host-confirm", tool_id="clarify", action="ask", status="waiting_user"
            )
            child.steps.insert(0, question)
            child.status = "waiting_user"
            apply_plan_confirmation(child, step_id=question.step_id, confirmed=True)
            child.status = "completed"

        bound_context = {
            **context,
            **task_execution_context(child, step),
            "run_id": child.run_id,
            "step_id": step.step_id,
            "node_id": step.node_id,
            "call_id": call.call_id,
        }
        freeze_verification_contract(
            child, step, call, get_tool_action_spec(step.tool_id, step.action), bound_context
        )
        if is_file:
            from app.application.agent_orchestrator.artifact_files import store_scoped_run_file
            from app.application.agent_orchestrator.business_action_ledger import canonical_hash
            from app.application.agent_orchestrator.run_models import artifact_from_dict

            artifact = store_scoped_run_file(
                b"customer,quantity\nDescendant-only fact,3\n",
                name="descendant.csv",
                context={**bound_context, "input_sha256": canonical_hash(step.params)},
            )
            output = {"success": True, "artifacts": [artifact]}
            child.artifacts = [artifact_from_dict(artifact)]
            state.leaf_artifact = artifact
        else:
            with tenant_scope(state.actor.tenant_id):
                output = _registered_router_customers("query", step.params, context, "admin", "")
        assert output["success"] is True
        step.output, call.output = copy.deepcopy(output), copy.deepcopy(output)
        step.status = call.status = "completed"
        child.final_output = copy.deepcopy(output)
        bind_execution_receipt(call)
        assert (
            verify_step_result(run=child, step=step, call=call, context=bound_context)["status"]
            == "verified"
        )
        state.repository.save(child)
        # Saving a child with parent_run_id now admits the subtask contract
        # and attaches the child in the same SQL transaction. Reload the
        # parent instead of CAS-writing a stale pre-admission snapshot.
        parent = state.repository.get(parent_id)
        if child.run_id not in (parent.metadata.get("child_results") or {}):
            changed = copy.deepcopy(parent)
            assert attach_child_result(changed, child)
            assert state.repository.save_if_unchanged(changed, parent)
            parent = state.repository.get(parent_id)
        assert child.run_id in (parent.metadata.get("child_results") or {})
        state.descendant_ids.append(child.run_id)
        parent_id = child.run_id
    assert resume_ready_xiaox_runs(repository=state.repository) == 1
    completed = state.drain(state.parent_id)
    assert completed.status == "completed", completed.final_output
    state.delivery_task_id = completed.metadata["task_context"]["task_id"]
    return state


@pytest.mark.parametrize("fault", ["none", "stale_report", "concurrent_version"])
def test_delivery_rechecks_and_locks_child_results_only_descendants(
    nested_delivery, monkeypatch, fault
):
    from app.application.ai_chat import queued_chat_delivery as delivery
    from app.db.models.purchase_unit import PurchaseUnit
    from app.infrastructure.tenant_scope import tenant_scope

    state = nested_delivery
    url = f"/api/agent/tasks/{state.delivery_task_id}/delivery"
    response = state.client.get(url)
    assert response.status_code == 200, response.text
    manifest = response.json()["data"]["manifest"]
    leaf_id = state.descendant_ids[-1]
    leaf = state.repository.get(leaf_id)
    assert "xiaox_runtime" not in leaf.metadata
    assert leaf.tool_calls[0].metadata["verification"]["status"] == "verified"
    if fault == "stale_report":
        with tenant_scope(state.actor.tenant_id), state.actor.factory.begin() as db:
            db.get(PurchaseUnit, state.nested_record_id).contact_phone = "changed-after-review"
        # The persisted, internally valid old report is still 'verified'. It
        # cannot replace a fresh read of the grandchild's actual business row.
        assert state.repository.get(leaf_id).to_dict() == leaf.to_dict()
    elif fault == "concurrent_version":
        build = delivery._delivery_manifest

        def changed_after_read(repository, observed):
            result = build(repository, observed)
            assert set(state.descendant_ids).issubset(result[1])
            before = repository.get(leaf_id)
            after = copy.deepcopy(before)
            after.add_event("test.concurrent.descendant", "Late grandchild revision")
            assert repository.save_if_unchanged(after, before)
            return result

        monkeypatch.setattr(delivery, "_delivery_manifest", changed_after_read)
    response = state.client.post(
        url,
        json={
            "decision": "accept",
            "request_id": "nested-acceptance",
            "manifest_sha256": manifest["manifest_sha256"],
        },
    )
    assert response.status_code == (200 if fault == "none" else 409), response.text
    assert bool(state.repository.get(state.parent_id).metadata.get("delivery_acceptances")) is (
        fault == "none"
    )
    assert state.effect_count() == 2  # original write plus the explicit fixture row


@pytest.mark.parametrize("nested_delivery", ["file"], indirect=True)
@pytest.mark.parametrize("fault", ["none", "bytes", "revoked"])
def test_final_delivery_includes_only_proven_deep_files_and_rechecks_bytes_and_owner(
    nested_delivery, fault
):
    from app.application.agent_orchestrator.artifact_files import artifact_path
    from app.db.models.user import User

    state = nested_delivery
    url = f"/api/agent/tasks/{state.delivery_task_id}/delivery"
    response = state.client.get(url)
    assert response.status_code == 200, response.text
    manifest = response.json()["data"]["manifest"]
    artifact, leaf_id = state.leaf_artifact, state.descendant_ids[-1]
    assert manifest["artifacts"] == [
        {
            "run_id": leaf_id,
            "artifact_id": artifact["artifact_id"],
            "sha256": artifact["metadata"]["sha256"],
            "name": "descendant.csv",
            "uri": artifact["uri"],
        }
    ]
    assert state.repository.get(state.child_id).artifacts == []
    if fault == "bytes":
        artifact_path(leaf_id, artifact["artifact_id"]).write_bytes(b"changed,999\n")
    elif fault == "revoked":
        with state.actor.factory.begin() as db:
            db.get(User, state.actor.user_id).is_active = False
    response = state.client.post(
        url,
        json={
            "decision": "accept",
            "request_id": "leaf-file-signoff",
            "manifest_sha256": manifest["manifest_sha256"],
        },
    )
    assert response.status_code in ({200} if fault == "none" else {401, 403, 409}), response.text
    assert bool(state.repository.get(state.parent_id).metadata.get("delivery_acceptances")) is (
        fault == "none"
    )


@pytest.mark.parametrize("nested_delivery", ["confirmation"], indirect=True)
def test_delivery_accepts_a_confirmed_original_control_step(nested_delivery):
    state = nested_delivery
    leaf = state.repository.get(state.descendant_ids[-1])
    assert leaf.steps[0].output["answer_confirmed"] is True
    assert all(call.step_id != leaf.steps[0].step_id for call in leaf.tool_calls)
    url = f"/api/agent/tasks/{state.delivery_task_id}/delivery"
    observed = state.client.get(url)
    assert observed.status_code == 200, observed.text
    decided = state.client.post(
        url,
        json={
            "decision": "accept",
            "request_id": "confirmed-nested-acceptance",
            "manifest_sha256": observed.json()["data"]["manifest"]["manifest_sha256"],
        },
    )
    assert decided.status_code == 200, decided.text
    assert state.effect_count() == 2
