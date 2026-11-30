from __future__ import annotations

import asyncio
import copy
import json

import pytest
from pydantic import ValidationError

from app.application.group_chat.dispatch_targeting import DispatchPlan, DispatchTargeting
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def candidate(employee_id, capabilities=("read",), **overrides):
    return {
        "employee_id": employee_id,
        "name": employee_id,
        "capability_id": f"employee.{employee_id}.execute",
        "version": "1",
        "contract_digest": f"digest-{employee_id}",
        "authorized": True,
        "enabled": True,
        "runtime_ok": True,
        "capabilities": [{"key": key, "description": key} for key in capabilities],
        "health_status": "available",
        "capacity": {"remaining_concurrency": 1, "queue_depth": 0},
        "authorized_tool_ids": ["business_db.read"],
        "execution_environment": ["linux", "local"],
        "verified_qualifications": [],
        **overrides,
    }


def need(**overrides):
    return {
        "task_id": "read",
        "goal": "Read and reconcile the authorized records",
        "capability_ids": ["read"],
        "outputs": ["reconciled report"],
        "acceptance": ["independent readback matches original records"],
        **overrides,
    }


def test_real_quality_and_cost_beat_vendor_name_and_roster_order():
    low = candidate(
        "codex-super-employee",
        performance={"verified_successes": 2, "verified_failures": 9, "cost_units": 90},
    )
    high = candidate(
        "new-specialist",
        performance={"verified_successes": 12, "verified_failures": 1, "cost_units": 1},
    )
    for rows in ([low, high], [high, low]):
        ranked = DispatchTargeting.rank_candidates(need(), rows)
        assert ranked["selected_employee_ids"] == ["new-specialist"]
        assert (
            ranked["candidates"][0]["components"]["efficiency"]
            > ranked["candidates"][1]["components"]["efficiency"]
        )
    renamed = [dict(low, employee_id="aaa"), dict(high, employee_id="zzz")]
    assert DispatchTargeting.rank_candidates(need(), renamed)["selected_employee_ids"] == ["zzz"]


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"authorized": False}, "not_authorized"),
        ({"enabled": False}, "disabled"),
        ({"health_status": "offline"}, "offline"),
        ({"capabilities": []}, "capability_gap"),
    ],
)
def test_ineligible_employee_cannot_win_with_forged_performance(changes, reason):
    bad = candidate("bad", performance={"verified_successes": 10000}, **changes)
    report = DispatchTargeting.rank_candidates(need(), [bad, candidate("good")])
    assert report["selected_employee_ids"] == ["good"]
    assert reason in report["excluded"][0]["excluded_reasons"]


def test_declared_qualification_cannot_satisfy_verified_requirement():
    row = candidate("claims-qualified", qualifications=["accountant"])
    report = DispatchTargeting.rank_candidates(need(qualifications=["accountant"]), [row])
    assert report["status"] == "blocked"
    assert "qualification_unverified" in report["excluded"][0]["excluded_reasons"]


def test_busy_best_employee_uses_ready_alternative_or_returns_queue():
    busy = candidate("best", health_status="busy", performance={"verified_successes": 100})
    assert DispatchTargeting.rank_candidates(need(), [busy, candidate("alternate")])[
        "selected_employee_ids"
    ] == ["alternate"]
    report = DispatchTargeting.rank_candidates(need(), [busy])
    assert report["status"] == "queued"
    assert report["selected_employee_ids"] == []


def test_professional_gap_and_missing_model_interpretation_fail_closed():
    report = DispatchTargeting.rank_candidates(
        need(capability_ids=["payroll"]), [candidate("reader")]
    )
    assert report["missing_capabilities"] == ["payroll"]
    assert report["status"] == "blocked"
    assert (
        DispatchTargeting.heuristic_dispatch_targets(
            [candidate("codex-super-employee")], "Python API bug"
        )
        == []
    )
    assert DispatchTargeting.dispatch_difficulty("简单全部UI修复") == "unassessed"


def test_busy_single_employee_keeps_a_contract_for_original_durable_queue():
    plan = DispatchPlan.model_validate({"tasks": [need()]})
    assignments, evidence = DispatchTargeting.assign_plan(
        plan, [candidate("busy", health_status="busy")]
    )
    assert assignments[0]["dispatch_contract"]["employee_id"] == "busy"
    assert evidence["status"] == "queued"
    assert evidence["assignments"] == {"read": "busy"}
    bounded = DispatchPlan.model_validate(
        {"tasks": [need(estimated_seconds=1.0)], "deadline_seconds": 2.0}
    )
    assert (
        DispatchTargeting.assign_plan(bounded, [candidate("busy", health_status="busy")])[0] == []
    )


def test_semantic_description_score_is_not_an_authorization():
    rows = [candidate("a", ()), candidate("b", (), authorized=False)]
    report = DispatchTargeting.rank_candidates(
        need(capability_ids=[], semantic_scores={"a": 0.7, "b": 1.0}), rows
    )
    assert report["selected_employee_ids"] == ["a"]


@pytest.mark.parametrize(
    "tasks",
    [
        [need(), need()],
        [need(depends_on=["missing"])],
        [need(depends_on=["read"])],
        [need(semantic_scores={"a": float("nan")})],
    ],
)
def test_invalid_or_duplicate_task_contract_cannot_start(tasks):
    with pytest.raises(ValidationError):
        DispatchPlan.model_validate({"tasks": tasks})


def test_budget_slices_require_coverage_and_cannot_exceed_total():
    for tasks in ([need()], [need(estimated_cost_units=3)]):
        with pytest.raises(ValidationError):
            DispatchPlan.model_validate({"tasks": tasks, "max_cost_units": 2})
    bounded = DispatchPlan.model_validate(
        {"tasks": [need(estimated_cost_units=2)], "max_cost_units": 4}
    )
    assignments, _ = DispatchTargeting.assign_plan(bounded, [candidate("reader")])
    assert type(assignments[0]["dispatch_contract"]["parent_budget_limit_units"]) is int
    assert assignments[0]["dispatch_contract"]["parent_budget_limit_units"] == 4


def test_independent_specialists_choose_ready_scores_without_loading_solver(monkeypatch):
    import builtins

    original_import = builtins.__import__

    def without_solver(name, *args, **kwargs):
        if name.startswith("ortools"):
            raise AssertionError("Independent employee pools do not require the solver")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_solver)
    plan = DispatchPlan.model_validate(
        {
            "max_cost_units": 4,
            "tasks": [
                need(estimated_cost_units=2, semantic_scores={"reader": 0.7, "busy": 1.0}),
                need(
                    task_id="write",
                    goal="Produce the independent report",
                    capability_ids=["write"],
                    estimated_cost_units=2,
                ),
            ],
        }
    )
    rows = [
        candidate("busy", health_status="busy"),
        candidate("reader"),
        candidate("writer", ("write",)),
        candidate("untrusted", ("read", "write"), authorized=False),
    ]
    assignments, decision = DispatchTargeting.assign_plan(plan, rows)
    assert decision["optimizer"] == "independent_optimal"
    assert decision["assignments"] == {"read": "reader", "write": "writer"}
    assert all(row["dispatch_contract"]["parent_budget_limit_units"] == 4 for row in assignments)
    rows[1]["capacity"]["remaining_concurrency"] = 0
    assignments, decision = DispatchTargeting.assign_plan(plan, rows)
    assert assignments == [] and decision["reason"] == "batch_capacity_waiting"


@pytest.mark.parametrize(
    "duration,deadline,reason",
    [(86400 * 30, None, "assignment_horizon_exceeded"), (None, 10.0, "deadline_estimate_missing")],
)
def test_independent_assignment_keeps_horizon_and_deadline_guards(duration, deadline, reason):
    plan = DispatchPlan.model_validate(
        {
            "deadline_seconds": deadline,
            "tasks": [
                need(estimated_seconds=duration),
                need(
                    task_id="write",
                    goal="Produce the independent report",
                    capability_ids=["write"],
                    estimated_seconds=duration,
                ),
            ],
        }
    )
    assignments, decision = DispatchTargeting.assign_plan(
        plan, [candidate("reader"), candidate("writer", ("write",))]
    )
    assert assignments == [] and decision["reason"] == reason


@pytest.mark.parametrize("deadline,reader", [(10.0, "reader"), (None, "flexible")])
def test_solver_assigns_specialists_globally_with_shared_capacity(deadline, reader):
    plan = DispatchPlan.model_validate(
        {
            "deadline_seconds": deadline,
            "tasks": [
                need(estimated_seconds=10.0, semantic_scores={"flexible": 1.0, "reader": 0.8}),
                need(
                    task_id="write",
                    goal="Produce the approved report",
                    capability_ids=["write"],
                    estimated_seconds=10.0,
                ),
            ],
        }
    )
    members = [candidate("flexible", ("read", "write")), candidate("reader")]
    assignments, decision = DispatchTargeting.assign_plan(plan, members)
    assert decision["optimizer"] == "cp_sat_optimal"
    assert [
        (a["dispatch_contract"]["requirements"]["task_id"], a["employee_id"]) for a in assignments
    ] == [("read", reader), ("write", "flexible")]
    assert all(a["assigned_task"] != "entire original work" for a in assignments)
    assert decision["assignments"] == {"read": reader, "write": "flexible"}
    assert decision["tasks"]["read"]["selected_employee_ids"] == [reader]


def test_conflicting_resource_cannot_fit_impossible_deadline():
    plan = DispatchPlan.model_validate(
        {
            "deadline_seconds": 10.0,
            "tasks": [
                need(estimated_seconds=10.0, resource_keys=["book:1"]),
                need(
                    task_id="other",
                    goal="Update another section",
                    estimated_seconds=10.0,
                    resource_keys=["book:1"],
                ),
            ],
        }
    )
    assignments, decision = DispatchTargeting.assign_plan(plan, [candidate("a"), candidate("b")])
    assert assignments == []
    assert decision["reason"] == "assignment_infeasible"


def test_assignment_snapshot_and_multiple_tasks_for_one_employee_are_preserved():
    plan = DispatchPlan.model_validate(
        {
            "tasks": [
                need(),
                need(task_id="check", goal="Check the first result", depends_on=["read"]),
            ]
        }
    )
    original = candidate("reader")
    assignments, _ = DispatchTargeting.assign_plan(plan, [original])
    original["version"] = "2"
    assert len(DispatchTargeting.build_dispatch_assignments("parent", assignments)) == 2
    assert all(row["version"] == "1" for row in assignments)
    assert DispatchTargeting.build_dispatch_assignments("parent", [original]) == []


def test_semantic_router_revalidates_roster_after_model_and_blocks_removed_member():
    from app.application.group_chat.discussion_router import GroupDiscussion

    async def complete(messages):
        return {"success": True, "content": json.dumps({"tasks": [need()]})}

    router = GroupDiscussion(
        None,
        None,
        complete=complete,
        timeout=lambda: 1,
        reply=None,
        route=None,
        prepare=lambda plan, rows: [],
    )
    assignments, reason = asyncio.run(
        router.route_after_discussion(
            group={},
            task="read",
            candidates=[candidate("removed")],
            discussion_turns=[],
            mentions=None,
        )
    )
    assert assignments == []
    assert "capability_or_capacity_gap" in reason


def test_candidate_projection_reloads_authority_without_roster_override(tmp_path):
    from app.application.ai_group_chat_service import AiGroupChatService

    live = [candidate("a")]
    svc = AiGroupChatService(
        storage_root=tmp_path, dispatch_candidate_loader=lambda _: copy.deepcopy(live)
    )
    roster = [{"employee_id": "a", "authorized": False, "version": "forged"}]
    assert svc._live_dispatch_candidates(roster)[0]["version"] == "1"
    live.clear()
    assert svc._live_dispatch_candidates(roster) == []


@pytest.mark.parametrize(
    "weights",
    [
        {"match": 0.0, "verified_quality": 0.5, "capacity": 0.4, "efficiency": 0.1},
        {"match": float("nan"), "verified_quality": 0.5, "capacity": 0.4, "efficiency": 0.1},
        {"match": 0.4, "verified_quality": 0.5, "capacity": 0.4, "efficiency": 0.1},
        {"match": 1.0},
    ],
)
def test_untrusted_weight_shapes_cannot_change_policy(weights):
    with pytest.raises(ValueError, match="weights"):
        DispatchTargeting.rank_candidates(need(), [candidate("a")], weights=weights)


def test_learned_weight_cannot_override_current_permission_or_qualification():
    weights = {"match": 0.01, "verified_quality": 0.97, "capacity": 0.01, "efficiency": 0.01}
    blocked = candidate("excellent", authorized=False, performance={"verified_successes": 1000})
    assert DispatchTargeting.rank_candidates(need(), [blocked, candidate("new")], weights=weights)[
        "selected_employee_ids"
    ] == ["new"]
    assert (
        DispatchTargeting.rank_candidates(
            need(qualifications=["audited"]), [candidate("new")], weights=weights
        )["status"]
        == "blocked"
    )


@pytest.mark.parametrize(
    "state,scope_change,expected",
    [
        ("queued", "", "queued"),
        ("completed", "", "verifying"),
        ("queued", "tenant", None),
        ("queued", "group", None),
    ],
)
def test_group_progress_reads_original_sql_without_trusting_self_report(
    tmp_path, monkeypatch, trusted_actor, state, scope_change, expected
):
    from app.application.agent_orchestrator import run_repository
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.ai_group_chat_service import AiGroupChatService

    owner = trusted_actor(user_id=9, role="admin")
    repository = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: repository)
    svc = AiGroupChatService(storage_root=tmp_path, runtime_context=owner.context)
    group = svc.create_group(user_id=owner.user_id, name="原账本投影")
    context = {**owner.context, "group_id": group["id"]}
    if scope_change == "tenant":
        context["tenant_id"] = "88"
    if scope_change == "group":
        context["group_id"] = "another-group"
    contract = {"employee_id": "worker", "requirements": {"task_id": "part"}}
    child = AgentRun(user_id=str(owner.user_id), message="child", status=state)
    child.metadata.update(runtime_context=context, dispatch_contract=contract)
    child.final_output = {"success": True, "summary": "The employee says all work is complete"}
    parent = AgentRun(user_id=str(owner.user_id), message="parent", status="queued")
    parent.metadata.update(
        runtime_context=context,
        dispatch_batch={
            "work_order_id": "order",
            "children": {
                "part": {
                    "run_id": child.run_id,
                    "employee_id": "worker",
                    "contract_sha256": canonical_hash(contract),
                    "budget_units": 2,
                }
            },
        },
    )
    repository.save(parent)
    repository.save(child)
    svc._append_messages(
        [
            svc._message_row(
                user_id=owner.user_id,
                group_id=group["id"],
                role="ai",
                sender_id="worker",
                sender_name="Worker",
                sender_avatar="",
                body="Queued",
                kind="work_report",
                status="queued",
                work_order_id="order",
                payload={
                    "success": True,
                    "raw": {"run_id": child.run_id, "parent_run_id": parent.run_id},
                },
            )
        ]
    )
    rows = svc.get_messages(user_id=owner.user_id, group_id=group["id"])
    progress = [row for row in rows if row.get("kind") == "work_progress"]
    assert [row["status"] for row in progress] == ([expected] if expected else [])
    assert all(row["payload"]["success"] is False for row in progress)
    assert not any(row.get("kind") == "work_acceptance" for row in rows)
    assert svc.get_messages(user_id=owner.user_id, group_id=group["id"]) == rows
    assert repository.get(child.run_id).status == state
