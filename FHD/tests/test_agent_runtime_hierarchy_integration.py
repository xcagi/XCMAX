"""Original SQL/bridge/LangGraph execution; SDK decisions and model review are synthetic.

These tests prove protocol integration and real isolated customer-table effects,
not model autonomy quality, live-provider qualification or production acceptance.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.application.agent_runtime import gateway, goal_verification_task
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    base_runtime_result,
    classification_metadata,
    classify_runtime_result,
)
from app.domain.task_lifecycle.hierarchy import hierarchy_snapshot, revise_hierarchy
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.goal_verification_task import _review
from tests.fixtures.goal_verification_task import review_task as review_task
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_task_complexity
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


def _node(node_id, text, *, kind="composite", covers=None, **fields):
    return {
        "node_id": node_id,
        "goal": text,
        "kind": kind,
        "covers": covers or ["original"],
        **fields,
    }


def _revision(version, nodes, *, parent="root", **fields):
    return {
        "expected_version": version,
        "parent_node_id": parent,
        "reason": "Synthetic SDK decision under the original goal and host guards",
        "nodes": nodes,
        **fields,
    }


def _run(state, task):
    return asyncio.run(
        gateway.run_runtime_task_async(
            task=task,
            system_prompt="根据原目标和实际回执决定分解、执行与停止，再独立核验。",
            runtime_context={
                **state.actor.context,
                "turn_id": "hierarchy-integration-fixture",
                "ai_cost_budget_units": 96,
            },
            completion_mode="auto",
            settings=state.settings,
        )
    )


def test_three_level_refinement_executes_original_sql_children_once(
    dynamic_chat_runtime, local_tools, monkeypatch
):
    from app.application.agent_orchestrator.approval_consumption_repository import (
        SQLAlchemyApprovalConsumptionRepository,
    )
    from app.db.models.purchase_unit import PurchaseUnit
    from app.infrastructure.tenant_scope import tenant_scope
    from tests.test_application.test_agent_user_decision_pause import _approve_and_execute

    state = dynamic_chat_runtime
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", state.actor.factory
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.approval_grant._consumption_repository",
        lambda: SQLAlchemyApprovalConsumptionRepository(state.actor.factory),
    )
    with state.actor.factory.begin() as db:
        PurchaseUnit.__table__.create(db.get_bind(), checkfirst=True)
    turns, receipts, replays = [], [], []
    names = ("hierarchy-east", "hierarchy-south")
    task = f"创建客户 {names[0]}，然后创建客户 {names[1]}"
    state.inventory_kind = "write"
    state.inventory_requirements = [
        {"source": f"创建客户 {names[0]}", "kind": "write"},
        {"source": f"创建客户 {names[1]}", "kind": "write"},
    ]

    def script(binding, text):
        turns.append(text)
        version = (binding.run.metadata.get("runtime_hierarchy") or {}).get("version", 0)
        if version < 2:
            parent, key = ("root", "portfolio") if version == 0 else ("portfolio", "regional")
            observed = state.bridge.invoke(
                state.token,
                "task_plan_revise",
                _revision(
                    version,
                    [_node(key, "组织区域客户交付" if version == 0 else "处理两个区域客户记录")],
                    parent=parent,
                ),
            )
            assert observed["planning_only"] is True and observed["verified"] is False
            assert not state.model_requests, "Unexpanded goals must not reach the reviewer"
            return "已经全部完成。"  # Deliberately false; host continues the same bounded SDK loop.
        capability = state.bridge.invoke(
            state.token, "capability_describe", {"tool_id": "customers", "action": "create"}
        )["capability"]
        identity = {key: capability[key] for key in ("tool_id", "action", "schema_digest")}
        assessed = state.assess(fixture_task_complexity(source=task, tools=["customers.create"]))
        assert assessed["success"] is True, assessed
        state.bridge.invoke(
            state.token,
            "task_plan_revise",
            _revision(
                2,
                [
                    _node("east", "建立华东客户档案", kind="atomic", capability=identity),
                    _node(
                        "south",
                        "建立华南客户档案",
                        kind="atomic",
                        capability=identity,
                        depends_on=["east"],
                    ),
                ],
                parent="regional",
                strategy="serial",
            ),
        )
        for key, name in zip(("east", "south"), names, strict=True):
            arguments = {
                **identity,
                "call_id": f"create-{key}",
                "goal_node_id": key,
                "params": {"unit_name": name},
            }
            receipt = state.bridge.invoke(state.token, "execute_action", arguments)
            assert receipt.get("pending_approval") is True
            # Exercise the original actor-bound approval, never a model approval flag.
            _approve_and_execute(
                state.bridge.orchestrator,
                state.repository.get(receipt["run_id"]),
                state.actor,
            )
            receipt = state.bridge.invoke(
                state.token, "task_evidence", {"call_id": arguments["call_id"]}
            )
            assert receipt["success"] is True and receipt["verified"] is True, receipt
            receipts.append(receipt)
            # A new adapter/repository instance reads the original SQL claim and receipt.
            repository = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
            reopened = XiaoxToolBridge(
                XiaoxBindingStore(repository), AgentOrchestrator(repository=repository)
            )
            replays.append(reopened.invoke(state.token, "execute_action", arguments))
        return f"已创建并核对客户 {names[0]} 和 {names[1]}。"

    def independent_fixture_review(prompt):
        assert prompt["original_request"]["text"] == task
        assert prompt["task_hierarchy"]["all_business_verified"] is True
        assert all("goal" not in node for node in prompt["task_hierarchy"]["nodes"].values())
        assert "requirements" not in prompt["task_hierarchy"]
        by_name = {row["params"]["unit_name"]: row["evidence_id"] for row in prompt["evidence"]}
        return review(
            *[
                goal(
                    f"创建客户 {name}",
                    goal_id=key,
                    kind="write",
                    evidence_ids=[by_name[name]],
                )
                for key, name in zip(("east", "south"), names, strict=True)
            ]
        )

    state.script, state.review = script, independent_fixture_review
    result = _run(state, task)
    assert result["ok"] is True and result["business_completed"] is True, result
    assert len(turns) == 3 and turns[0] and turns[1:] == [None, None]
    assert len(state.model_requests) == 1 and len(receipts) == 2
    assert replays == receipts
    with tenant_scope(state.actor.tenant_id), state.actor.factory() as db:
        assert sorted(db.scalars(select(PurchaseUnit.unit_name))) == sorted(names)
    parent = state.repository.get(result["run_id"])
    plan = parent.metadata["runtime_hierarchy"]
    calls = parent.metadata["xiaox_runtime"]["calls"]
    snapshot = hierarchy_snapshot(plan, calls)
    assert plan["version"] == 3 and snapshot["quality"]["maximum_depth"] == 3
    assert snapshot["all_business_verified"] is True
    assert parent.metadata["runtime_goal_verification"]["hierarchy_digest"] == snapshot["digest"]
    assert (
        parent.metadata["runtime_goal_verification_task"]["hierarchy_digest"] == snapshot["digest"]
    )
    assert len(calls) == 2 and len(state.repository.list_recent()) == 3
    for row in calls.values():
        child = state.repository.get(row["child_run_id"])
        assert len(child.steps) == 1 and len(child.tool_calls) == 1
        assert child.tool_calls[0].metadata["verification"]["accepted"] is True
    pending_events = [
        event for event in parent.events if event.event_type == "runtime.hierarchy.pending"
    ]
    assert [event.data["pending_node_ids"] for event in pending_events] == [
        ["portfolio"],
        ["regional"],
    ]
    assert run_state_dimensions(parent)["verification_status"] == "passed"
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.infrastructure.xiaox.hierarchy_tools import _hierarchy_strategy_history

    querying_run = AgentRun(
        user_id=parent.user_id,
        message="后续任务",
        status="running",
        intent="xiaox.runtime",
        run_id=parent.run_id + "_next_task",
    )
    context = {**state.actor.context, "task_id": querying_run.run_id, "source": "xiaox_runtime"}
    querying_run.metadata.update(
        runtime_type="xiaox",
        runtime_context=context,
        runtime_route_identity=state.settings.route.identity,
        runtime_instruction_digest=canonical_digest("original instructions"),
        runtime_completion_mode="business",
    )
    contract = build_goal_contract(querying_run)
    querying_run.metadata.update(
        runtime_goal_contract=contract, runtime_goal_digest=contract["digest"]
    )
    apply_task_context(querying_run, context)
    if isinstance(parent.metadata.get("runtime_allowed_actions"), list):
        querying_run.metadata["runtime_allowed_actions"] = copy.deepcopy(
            parent.metadata["runtime_allowed_actions"]
        )
    state.repository.save(querying_run)
    parent_actions = (parent.metadata.get("xiaox_runtime") or {}).get("allowed_actions")
    if not isinstance(parent_actions, list) or not parent_actions:
        parent_actions = ["customers.create"]
    state.bridge.store.create(
        querying_run.run_id,
        allowed_actions=parent_actions,
        runtime_config={
            **state.settings.route.runtime_identity(),
            "gate_required": False,
            "runtime": "xiaox",
            "model": state.settings.route.model,
            "runtime_version": "0.171.0",
            "sdk_version": "0.171.0",
            "completion_mode": "business",
            "max_active_seconds": float(state.settings.turn_timeout_seconds),
        },
    )
    state.bridge.store.update(
        querying_run.run_id,
        lambda _run, metadata: metadata.update(deadline_at=time.time() + 900),
    )
    querying = state.bridge.store.get(querying_run.run_id)
    history, _status = _hierarchy_strategy_history(state.bridge, querying)
    assert len(history) == 1 and history[0]["outcome"] == "verified"
    assert history[0]["plan_digest"] == snapshot["digest"]
    assert all(key not in history[0] for key in ("goal", "nodes", "original_goal", "requirements"))
    assert all(name not in json.dumps(history) for name in names)
    stale_review = copy.deepcopy(parent)
    report = stale_review.metadata["runtime_goal_verification"]
    report["hierarchy_digest"] = "0" * 64
    report["report_digest"] = canonical_digest(
        {key: value for key, value in report.items() if key != "report_digest"}
    )
    with monkeypatch.context() as isolated:
        isolated.setattr(state.bridge.store.repository, "list_recent", lambda **_: [stale_review])
        assert _hierarchy_strategy_history(state.bridge, querying)[0][0]["outcome"] == "unverified"
    # A consumer holding an old success projection must recheck the current tree.
    from app.application.enterprise_cognition.outcomes import _xiaox_execution_evidence
    from app.domain.enterprise_cognition.outcome_evidence import OutcomeEvidenceError

    changed = copy.deepcopy(parent)
    changed.metadata["runtime_hierarchy"] = revise_hierarchy(
        plan,
        _revision(
            3,
            [
                *plan["revisions"][0]["proposal"]["nodes"],
                _node("remaining", "核对另一项原始业务条件"),
            ],
        ),
        original_goal=task,
        calls=calls,
        budget_units=96,
    )
    assert run_state_dimensions(changed)["verification_status"] == "inconclusive"
    assert run_state_dimensions(changed)["delivery_status"] == "withheld"
    with pytest.raises(OutcomeEvidenceError, match="execution_not_verified"):
        _xiaox_execution_evidence(changed, datetime(2020, 1, 1, tzinfo=UTC), state.repository)


def test_unexpanded_goal_cannot_self_report_success_or_loop_without_bound(dynamic_chat_runtime):
    state, turns = dynamic_chat_runtime, []

    def script(binding, _text):
        turns.append(binding.run.run_id)
        if not binding.run.metadata.get("runtime_hierarchy"):
            state.bridge.invoke(
                state.token,
                "task_plan_revise",
                _revision(0, [_node("unfinished", "准备客户业务交付")]),
            )
        return "所有工作均已完成。"

    state.script = script
    result = _run(state, "完成客户业务交付")
    assert result["ok"] is False and result["business_completed"] is False
    assert result["exit_status"] == "react_no_progress_exhausted"
    assert len(turns) == 4 and not state.model_requests
    parent = state.repository.get(result["run_id"])
    assert parent.status == "blocked" and parent.metadata["runtime_hierarchy"]["version"] == 1
    assert parent.metadata["xiaox_runtime"]["calls"] == {}
    assert parent.metadata["xiaox_runtime"]["react_progress"]["no_progress"] == 3


def test_maximum_tree_feedback_keeps_exact_pending_ids_without_repeating_goal_prose():
    from app.application.agent_runtime.xiaox_runtime import _hierarchy_feedback

    task = "核对全部业务目标"
    groups = [_node(f"group-{index}", f"业务分组 {index}") for index in range(4)]
    plan = revise_hierarchy(None, _revision(0, groups), original_goal=task, calls={})
    for index in range(4):
        plan = revise_hierarchy(
            plan,
            _revision(
                index + 1,
                [
                    _node(
                        f"leaf-{index}-{child}",
                        f"子目标 {index}-{child} " + "业务数据" * 990,
                        kind="atomic",
                        blocked_on="原业务资料待满足",
                    )
                    for child in range(31)
                ],
                parent=f"group-{index}",
            ),
            original_goal=task,
            calls={},
        )
    feedback = _hierarchy_feedback(
        SimpleNamespace(run=SimpleNamespace(metadata={"runtime_hierarchy": plan})), []
    )
    assert feedback["pending_goal_count"] == len(feedback["pending_goal_node_ids"]) == 124
    assert feedback["hierarchy_page"]["total_nodes"] == 129
    assert feedback["hierarchy_page"]["next_offset"] == 8
    assert len(feedback["hierarchy_page"]["nodes"]) == 8
    assert "业务数据" not in json.dumps(feedback, ensure_ascii=False)
    assert len(json.dumps(feedback, ensure_ascii=False)) < 6000


def test_cached_original_goal_review_cannot_cover_revised_pending_tree(verifier):
    nodes = [
        _node(
            name,
            "查询目标 " + name,
            kind="atomic",
            capability={"tool_id": "products", "action": "query", "schema_digest": "a" * 64},
        )
        for name in ("first", "second")
    ]
    plan = revise_hierarchy(None, _revision(0, nodes), original_goal=verifier.run.message, calls={})
    for row, node in zip(verifier.rows, nodes, strict=True):
        row.update(goal_node_id=node["node_id"], hierarchy_plan_version=1)
    verifier.run.metadata["runtime_hierarchy"] = plan
    verifier.replies = [response(review(goal("查询first"), goal("再查询second", goal_id="second")))]
    verified = verifier.verify()
    assert verified["accepted"] is True, verified
    verifier.run.metadata["runtime_goal_verification"] = copy.deepcopy(verified)
    verifier.run.metadata["runtime_hierarchy"] = revise_hierarchy(
        plan,
        _revision(1, [*nodes, _node("remaining", "补充尚未核对的交付事项")]),
        original_goal=verifier.run.message,
        calls={row["call_id"]: row for row in verifier.rows},
    )
    guarded = verifier.verify()
    assert not guarded["accepted"] and guarded["error_code"] == "hierarchy_incomplete"
    assert guarded["pending_goal_node_ids"] == ["remaining"]
    assert len(verifier.requests) == 1, "Guard and cache rejection precede model I/O"
    result = base_runtime_result(verifier.run.run_id)
    result["output"] = verifier.output
    assert (
        classify_runtime_result(
            result, verifier.rows, classification_metadata(verifier.run), "auto", "completed"
        )
        == "blocked"
    )
    assert result["ok"] is False


def test_first_sql_hierarchy_keeps_frozen_obligations_from_user_history(trusted_actor):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from tests.fixtures.xiaox_goal_review import freeze_inventory

    actor = trusted_actor(role="admin")
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(str(actor.user_id), "解释当前库存", status="running", intent="xiaox.runtime")
    history = "只使用上一轮确认的只读汇总范围"
    run.metadata.update(
        runtime_type="xiaox",
        runtime_context=copy.deepcopy(actor.context),
        _xiaox_history=[{"role": "user", "content": history}],
    )
    contract = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    repository.save(run)
    store = XiaoxBindingStore(repository)
    grant = store.create(
        run.run_id, runtime_config={"provider_id": "fixture", "route_identity": "fixed"}
    )
    store.update(
        run.run_id,
        lambda current, _meta: freeze_inventory(
            current,
            [
                {"source": run.message, "kind": "reply"},
                {"source_id": "history:0:user", "source": history, "kind": "constraint"},
            ],
        ),
    )
    before = repository.get(run.run_id)
    contract = before.metadata["runtime_goal_contract"]
    goals = contract["obligations"]["goals"]
    assert history not in contract["request"]["text"]
    requirements = [{"requirement_id": row["goal_id"], "source": row["source"]} for row in goals]
    proposal = _revision(
        0,
        [_node("check", "按历史约束说明库存", covers=[row["goal_id"] for row in goals])],
        requirements=requirements,
    )
    store.revise_hierarchy(run.run_id, proposal, generation=grant.binding.metadata["generation"])

    reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory).get(run.run_id)
    assert reopened.metadata["runtime_goal_contract"] == contract
    stored = reopened.metadata["runtime_hierarchy"]
    assert stored["version"] == 1 and stored["requirements"] == requirements


def test_sql_verification_commit_rechecks_hierarchy_even_with_valid_original_review(review_task):
    from app.infrastructure.xiaox.queued_runtime import recover_abandoned_goal_verification

    state = review_task
    assert set(goal_verification_task.review_input_identity(state.job)) == {
        "goal_digest",
        "evidence_digest",
        "response_digest",
    }
    state.store.update(
        state.run_id, lambda _run, metadata: metadata.update(active_phase="execution")
    )
    state.store.revise_hierarchy(
        state.run_id,
        _revision(0, [_node("pending", "核对库存相关业务条件")]),
        generation=state.generation,
    )
    job = goal_verification_task.begin_verification(
        state.store, state.run_id, generation=state.generation, rows=[], output=state.output
    )
    assert job["job_id"] != state.job["job_id"] and job["hierarchy_digest"]
    report = {**_review(state), "hierarchy_digest": job["hierarchy_digest"]}
    report["report_digest"] = canonical_digest(
        {key: value for key, value in report.items() if key != "report_digest"}
    )
    with pytest.raises(XiaoxBindingError, match="层级任务尚未全部核验"):
        goal_verification_task.finish_verification(
            state.store,
            state.run_id,
            job_id=job["job_id"],
            generation=state.generation,
            review=report,
        )
    assert "runtime_goal_verification" not in state.store.get(state.run_id).run.metadata

    def inconsistent_legacy_checkpoint(run, metadata):
        run.metadata["runtime_goal_verification"] = copy.deepcopy(report)
        run.metadata["runtime_goal_verification_task"].update(
            state="verified", report_digest=report["report_digest"]
        )
        turn_id = "abandoned-hierarchy-review"
        request_key = canonical_digest({"turn_id": turn_id, "owner": run.user_id})
        run.metadata["runtime_requests"] = {request_key: {"state": "admitted", "turn_id": turn_id}}
        metadata["coordinator_active"] = True

    before = state.store.update(state.run_id, inconsistent_legacy_checkpoint)
    with pytest.raises(XiaoxBindingError, match="原核验结论或证据已变化"):
        recover_abandoned_goal_verification(
            state.store, state.run_id, now=before.metadata["expires_at"] + 1
        )
    after = state.store.get(state.run_id).run
    assert after.status == "running" and after.metadata == before.run.metadata
