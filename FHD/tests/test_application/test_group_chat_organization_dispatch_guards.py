"""Regression contracts: one authorized AI employee may be dispatched at most once."""

from __future__ import annotations

import json

import pytest

from app.application.group_chat.discussion_router import GroupDiscussion
from app.application.group_chat.dispatch_targeting import DispatchTargeting
from app.application.group_chat.work_dispatch import WorkDispatch
from tests.fixtures.dispatch_contracts import assignment, employee_profile, plan_reply


def _members():
    return [
        employee_profile("lead", name="负责人"),
        employee_profile("audit", name="验收"),
        employee_profile("build", name="开发"),
    ]


def test_model_routing_never_admits_duplicates_or_non_object_payload():
    candidates = _members()
    parsed, _ = DispatchTargeting.parse_routing_json(
        '{"target_employee_ids":["audit","audit","lead","foreign",7,null,"build"]}',
        candidates,
    )
    assert parsed == ["audit", "lead", "build"]
    for malformed in ("[]", '"lead"', "42", "true", "null"):
        assert DispatchTargeting.parse_routing_json(malformed, candidates) == ([], "")
    assert (
        DispatchTargeting.parse_routing_json(
            '{"target_employee_ids":["foreign","foreign"]}', candidates
        )[0]
        == []
    )


def test_duplicate_roster_entries_do_not_generate_duplicate_work_assignments():
    duplicated = [_members()[0], _members()[0], {"employee_id": ""}, _members()[1]]
    dispatch = DispatchTargeting()
    targets = dispatch.pick_dispatch_targets(duplicated, "@所有人 执行", None)
    assert [m["employee_id"] for m in targets] == ["lead", "audit"]
    assignments = DispatchTargeting.build_dispatch_assignments("执行", duplicated)
    assert assignments == []  # A roster is not an execution contract.
    duplicate_contract = assignment("lead")
    assert DispatchTargeting.build_dispatch_assignments("执行", [duplicate_contract] * 2) == []
    assert [
        m["employee_id"] for m in DispatchTargeting.pick_responders(duplicated, "@所有人", None)
    ] == ["lead", "audit"]


@pytest.mark.asyncio
async def test_explicit_multi_employee_mentions_select_only_named_members():
    observed = []

    async def extract_requirements(messages):
        data = json.loads(messages[-1]["content"])
        observed.append(data)
        return plan_reply(data["candidates"])

    router = GroupDiscussion(
        None,
        lambda **kwargs: kwargs,
        complete=extract_requirements,
        timeout=lambda: 1.0,
        reply=extract_requirements,
        route=extract_requirements,
    )
    selected, rationale = await router.route_after_discussion(
        group={"name": "团队"},
        task="请完成这单",
        candidates=_members(),
        discussion_turns=[],
        mentions=["audit", "build"],
    )
    assert [member["employee_id"] for member in selected] == ["audit", "build"]
    assert [row["employee_id"] for row in observed[0]["candidates"]] == ["audit", "build"]
    assert all(row["dispatch_contract"]["requirements"]["acceptance"] for row in selected)

    selected, rationale = await router.route_after_discussion(
        group={"name": "团队"},
        task="请完成这单",
        candidates=_members(),
        discussion_turns=[],
        mentions=["revoked-employee"],
    )
    assert selected == []
    assert "没有" in rationale
    assert len(observed) == 1


@pytest.mark.asyncio
async def test_duplicate_members_never_repeat_work_dispatch_side_effect():
    dispatched = []

    async def execute(**kwargs):
        dispatched.append(kwargs["member"]["employee_id"])
        return {"status": "queued", "success": True, "summary": "已接单"}

    component = WorkDispatch(None, execute, lambda **kwargs: kwargs)
    messages, reports = await component.dispatch_work(
        group={"id": "g1"},
        members=[assignment("lead"), assignment("lead"), assignment("audit", task_id="part-1")],
        task="执行原任务",
        user_id=1,
        sender_name="用户",
        persist=False,
    )
    assert dispatched == []
    assert reports[0]["status"] == "blocked"
    assert messages[0]["payload"]["assignments"] == []
