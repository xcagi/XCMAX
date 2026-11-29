"""E26/E27 legacy chain requests cannot replay or promote historical receipts.

These are retirement contracts. Registered fixed-plan execution and recovery
are exercised against real SQL in test_continuity_canonical.
"""

from __future__ import annotations

import json

import pytest

from app.application.employee_runtime.task_continuity import ledger_path, load_employee_task_ledger
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.employee_business_chain import EMPLOYEES, business_plan
from tests.test_application.test_continuity_canonical import continuity_case as continuity_case
from tests.test_application.test_task_continuity_acceptance import _write_legacy_history


@pytest.fixture
def historical_chain(continuity_case):
    case = continuity_case
    _write_legacy_history(
        case.workspace,
        user_id=case.actor.user_id,
        tenant_id=case.actor.tenant_id,
    )
    return case, "legacy-original"


def _save(case, state):
    ledger_path(case.workspace).write_text(json.dumps(state), encoding="utf-8")
    return ledger_path(case.workspace).read_bytes()


def _assert_retired(case, task_id, before, operation, **payload):
    result = case.invoke(operation, task_id=task_id, **payload)
    assert result["success"] is False and result["business_success"] is False
    assert result["error_code"] == "legacy_continuity_reconciliation_required"
    assert result["requires_reconciliation"] is True
    assert ledger_path(case.workspace).read_bytes() == before
    assert case.calls == []
    assert case.repository.list_recent(user_id=str(case.actor.user_id)) == []
    return result


def test_retired_four_employee_chain_does_not_dispatch(historical_chain):
    case, task_id = historical_chain
    before = ledger_path(case.workspace).read_bytes()
    _assert_retired(case, task_id, before, "chain", **business_plan())


def test_failed_last_hop_cannot_replay_a_historical_export(historical_chain):
    case, task_id = historical_chain
    state = load_employee_task_ledger(case.workspace)
    state["tasks"][task_id]["chain"] = business_plan() | {
        "completed": {
            employee: f"historical-{index}" for index, employee in enumerate(EMPLOYEES[:3])
        }
    }
    before = _save(case, state)
    output = case.workspace / "historical-export.txt"
    output.write_text("existing export awaiting reconciliation", encoding="utf-8")
    original = output.read_bytes()
    for action in ("chain", "retry_handoff", "resume"):
        _assert_retired(case, task_id, before, action, **business_plan())
        assert output.read_bytes() == original


def test_empty_legacy_chain_cannot_claim_business_success(historical_chain):
    case, task_id = historical_chain
    before = ledger_path(case.workspace).read_bytes()
    _assert_retired(case, task_id, before, "chain", employees=EMPLOYEES, permissions=["continue"])


def test_legacy_chain_permissions_cannot_reenable_dispatch(historical_chain):
    case, task_id = historical_chain
    plan = business_plan()
    plan["permissions"] = ["customers.query"]
    _assert_retired(case, task_id, ledger_path(case.workspace).read_bytes(), "chain", **plan)


def test_failed_self_handoff_does_not_expand_permissions(historical_chain):
    case, task_id = historical_chain
    state = load_employee_task_ledger(case.workspace)
    state["tasks"][task_id]["grants"][EMPLOYEES[0]] = ["customers.query"]
    before = _save(case, state)
    for _ in range(2):
        _assert_retired(
            case,
            task_id,
            before,
            "handoff",
            target_employee=EMPLOYEES[0],
            permissions=["reports.export"],
            delegated_tool="reports",
            delegated_action="export",
            delegated_params={"report_type": "sales"},
        )
    task = load_employee_task_ledger(case.workspace)["tasks"][task_id]
    assert task["grants"][EMPLOYEES[0]] == ["customers.query"]


@pytest.mark.parametrize("operation", ["handoff", "run_tools"])
def test_replay_cannot_read_another_tasks_receipt(historical_chain, operation):
    case, task_id = historical_chain
    state = load_employee_task_ledger(case.workspace)
    state["tasks"]["foreign-task"] = {
        "task_id": "foreign-task",
        "user_id": "22",
        "tenant_id": "22",
        "result_payload": {"private": "foreign-receipt"},
    }
    state["side_effects"]["shared-key"] = {
        "task_id": "foreign-task",
        "invocations": 1,
        "result": {"ok": True, "private": "foreign-receipt"},
    }
    before = _save(case, state)
    result = _assert_retired(
        case,
        task_id,
        before,
        operation,
        idempotency_key="shared-key",
        target_employee=EMPLOYEES[1],
        permissions=["customers.query"],
        delegated_tool="customers",
        delegated_action="query",
        delegated_params={},
    )
    assert "foreign-receipt" not in json.dumps(result)
