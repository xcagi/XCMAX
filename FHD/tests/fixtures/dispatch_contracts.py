"""Explicit authorized profiles and semantic-model replies for dispatch boundary tests."""

from __future__ import annotations

import hashlib
import json


def employee_profile(employee_id: str, **overrides):
    return {
        "employee_id": employee_id,
        "name": employee_id,
        "label": employee_id,
        "description": f"Provides independently verifiable {employee_id} outputs",
        "capability_id": f"employee.{employee_id}.execute",
        "capabilities": [{"key": f"specialty.{employee_id}"}],
        "version": "1.0",
        "contract_digest": hashlib.sha256(employee_id.encode()).hexdigest(),
        "authorized": True,
        "executable": True,
        "health_status": "available",
        "authorized_tool_ids": ["employee.execute"],
        "verified_qualifications": [],
        "execution_environment": ["local"],
        "capacity": {"remaining_concurrency": 1, "estimated_wait_seconds": 0},
        "limits": {"max_concurrency": 1},
        "execution": {"tool_id": "employee", "action": "execute"},
        **overrides,
    }


def plan_reply(candidates, goal: str = "完成工作"):
    tasks = []
    for index, employee in enumerate(candidates):
        employee_id = employee["employee_id"]
        tasks.append(
            {
                "task_id": f"part-{index}",
                "goal": f"{goal}：{employee_id} 的独立输出",
                "capability_ids": [f"specialty.{employee_id}"],
                "outputs": [f"{employee_id} output"],
                "acceptance": ["Read the original business receipt independently"],
                "estimated_cost_units": 2,
                "estimated_seconds": 1,
                "semantic_scores": {employee_id: 1.0},
            }
        )
    return {
        "success": True,
        "content": json.dumps(
            {"tasks": tasks, "rationale": "按已声明专业能力分工"}, ensure_ascii=False
        ),
    }


def assignment(employee_id: str, *, task_id: str = "part-0", goal: str = "完成工作"):
    employee = employee_profile(employee_id)
    return {
        **employee,
        "assigned_task": goal,
        "assignment_focus": f"specialty.{employee_id}",
        "dispatch_contract": {
            "version": 1,
            "employee_id": employee_id,
            "employee_digest": employee["contract_digest"],
            "requirements": {"task_id": task_id, "goal": goal},
        },
    }


def install_profile_loader(service):
    """Only test-injected roster entries stand in for the live installed directory."""
    service._dispatch_candidate_loader = lambda _context: [
        employee_profile(member["employee_id"])
        for group in service._all_groups()
        for member in group.get("members", [])
        if member.get("employee_id") != "xcagi-assistant"
    ]
    return service
