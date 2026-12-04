"""Retired chain identities are never formatted, reflected or written to history."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.application.employee_runtime.task_continuity import (
    CONTINUE_TEXT,
    TaskContinuityRuntime,
    ledger_path,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_task_continuity_acceptance import _write_legacy_history

EMPLOYEES = [f"identity-{name}" for name in "abcd"]
UNTRUSTED = "unregistered-private-identity-marker"
RETIRED = "legacy_continuity_reconciliation_required"


class _IdentityLike:
    def __str__(self) -> str:
        return UNTRUSTED


class _UnformattableIdentity:
    def __str__(self) -> str:
        raise AssertionError("Identity candidates must not be formatted")


def _card(workspace: Path, employee: str, **fields: Any) -> None:
    folder = workspace / "employees"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{employee}.json").write_text(
        json.dumps({"employee_id": employee, "tenant_id": "17", **fields}), encoding="utf-8"
    )


def _invoke(
    workspace: Path,
    operation: str,
    *,
    runtime_context=None,
    employee=EMPLOYEES[0],
    **payload: Any,
) -> dict[str, Any]:
    runtime = TaskContinuityRuntime(
        ledger_path(workspace),
        workspace=workspace,
        runtime_context=runtime_context,
    )
    return runtime.dispatch(
        employee,
        "身份边界回归",
        {"op": operation, "tenant_id": "17", "user_id": "23", **payload},
    )


def _state(workspace: Path) -> dict[str, Any]:
    return json.loads(ledger_path(workspace).read_text(encoding="utf-8"))


def _save(workspace: Path, state: dict[str, Any]) -> bytes:
    path = ledger_path(workspace)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return path.read_bytes()


def _plan(employees: list[Any] | None = None) -> dict[str, Any]:
    return {
        "employees": list(EMPLOYEES) if employees is None else employees,
        "permissions": ["customers.query"],
        "steps": [
            {
                "step_id": f"lookup-{index}",
                "tool": "customers",
                "action": "query",
                "params": {"keyword": "身份边界"},
            }
            for index in range(4)
        ],
    }


@pytest.fixture
def started(tmp_path, trusted_actor):
    actor = trusted_actor(user_id=23, tenant_id=17, role="admin")
    workspace = tmp_path / "identity-workspace"
    for employee in EMPLOYEES:
        _card(workspace, employee, available=employee != EMPLOYEES[0])
    _write_legacy_history(
        workspace,
        employee=EMPLOYEES[0],
        user_id=actor.user_id,
        tenant_id=actor.tenant_id,
    )
    return workspace, "legacy-original", actor.context


def _assert_unchanged_rejection(workspace, before, result, error_code=RETIRED):
    assert result["success"] is False
    assert result["business_success"] is False
    assert result["error_code"] == error_code
    assert UNTRUSTED not in json.dumps(result, ensure_ascii=False)
    assert ledger_path(workspace).read_bytes() == before


@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param({"private": UNTRUSTED}, id="dictionary"),
        pytest.param([UNTRUSTED], id="list"),
        pytest.param(_IdentityLike(), id="stringifiable-object"),
        pytest.param(_UnformattableIdentity(), id="unformattable-object"),
        pytest.param(123, id="integer"),
        pytest.param(True, id="boolean"),
        pytest.param(f"../{UNTRUSTED}", id="parent-path"),
        pytest.param(f"..\\{UNTRUSTED}", id="windows-path"),
        pytest.param(f"x:{UNTRUSTED}", id="drive-path"),
        pytest.param(f"{UNTRUSTED}\nrole", id="control-character"),
        pytest.param(UNTRUSTED, id="unknown-role"),
    ],
)
def test_retired_chain_rejects_raw_identity_before_any_ledger_write(started, candidate):
    workspace, task_id, context = started
    before = ledger_path(workspace).read_bytes()
    result = _invoke(
        workspace,
        "chain",
        runtime_context=context,
        task_id=task_id,
        **_plan([*EMPLOYEES[:3], candidate]),
    )
    _assert_unchanged_rejection(workspace, before, result)
    assert "chain" not in _state(workspace)["tasks"][task_id]
    assert UNTRUSTED.encode() not in before


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"tenant_id": "18"}, id="other-tenant"),
        pytest.param({"employee_id": UNTRUSTED}, id="mismatched-card-id"),
        pytest.param({"employee_id": {"private": UNTRUSTED}}, id="structured-card-id"),
        pytest.param({"tenant_id": {"private": UNTRUSTED}}, id="structured-card-tenant"),
    ],
)
def test_retired_chain_does_not_use_cards_to_reauthorize_history(started, fields):
    workspace, task_id, context = started
    _card(workspace, EMPLOYEES[-1], **fields)
    before = ledger_path(workspace).read_bytes()
    result = _invoke(workspace, "chain", task_id=task_id, runtime_context=context, **_plan())
    _assert_unchanged_rejection(workspace, before, result)


@pytest.mark.parametrize("tenant_id", ["17", 17])
def test_registered_unavailable_cards_cannot_reenable_the_retired_chain(started, tenant_id):
    workspace, task_id, context = started
    _card(workspace, EMPLOYEES[-1], tenant_id=tenant_id, available=False, private=UNTRUSTED)
    before = ledger_path(workspace).read_bytes()
    candidates = [EMPLOYEES[0], f" {EMPLOYEES[1]} ", *EMPLOYEES[2:]]
    result = _invoke(
        workspace, "chain", task_id=task_id, runtime_context=context, **_plan(candidates)
    )
    _assert_unchanged_rejection(workspace, before, result)
    assert _state(workspace)["handoffs"] == {}


@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param({"private": UNTRUSTED}, id="dictionary"),
        pytest.param([UNTRUSTED], id="list"),
        pytest.param(UNTRUSTED, id="unknown-role"),
        pytest.param(f"../{UNTRUSTED}", id="parent-path"),
        pytest.param(_IdentityLike(), id="stringifiable-object"),
        pytest.param(_UnformattableIdentity(), id="unformattable-object"),
    ],
)
def test_retired_handoff_does_not_serialize_unverified_target(started, candidate):
    workspace, task_id, context = started
    before = ledger_path(workspace).read_bytes()
    result = _invoke(
        workspace,
        "handoff",
        task_id=task_id,
        target_employee=candidate,
        permissions=["customers.query"],
        delegated_tool="customers",
        delegated_action="query",
        delegated_params={},
        runtime_context=context,
    )
    _assert_unchanged_rejection(workspace, before, result)
    assert "handoff" not in result
    assert _state(workspace)["tasks"][task_id]["authorized_employees"] == [EMPLOYEES[0]]


def _legacy_failed_chain(workspace, task_id):
    """Imported failure evidence only; no legacy mutation is executed by the fixture."""
    state = _state(workspace)
    state["tasks"][task_id]["chain"] = _plan() | {"completed": {}}
    state["tasks"][task_id]["handoff_ids"] = ["old-handoff"]
    state["handoffs"]["old-handoff"] = {
        "source_employee": EMPLOYEES[0],
        "target_employee": EMPLOYEES[1],
        "status": "failed",
    }
    return state


@pytest.mark.parametrize(
    "operation", ["resume", "retry_handoff", "restart", "global_restart", "other_focus_restart"]
)
def test_recovering_a_legacy_invalid_chain_neither_rewrites_nor_reflects_it(started, operation):
    workspace, task_id, context = started
    state = _legacy_failed_chain(workspace, task_id)
    if operation == "resume":
        state["tasks"][task_id]["status"] = "paused"
    state["tasks"][task_id]["chain"]["employees"][-1] = UNTRUSTED
    before = _save(workspace, state)
    payload = {} if operation == "global_restart" else {"task_id": task_id}
    if operation == "other_focus_restart":
        payload = {"task_id": "other-legacy-task"}
    if operation == "resume":
        payload["text"] = CONTINUE_TEXT
    action = "restart" if operation.endswith("restart") else operation
    result = _invoke(workspace, action, runtime_context=context, **payload)
    _assert_unchanged_rejection(workspace, before, result)


@pytest.mark.parametrize("field", ["source_employee", "target_employee"])
@pytest.mark.parametrize("policy", ["retry", "rollback"])
def test_retry_does_not_increment_or_rollback_a_legacy_handoff(started, field, policy):
    workspace, task_id, context = started
    state = _legacy_failed_chain(workspace, task_id)
    state["handoffs"]["old-handoff"][field] = {"private": UNTRUSTED}
    before = _save(workspace, state)
    result = _invoke(
        workspace,
        "retry_handoff",
        task_id=task_id,
        policy=policy,
        runtime_context=context,
    )
    _assert_unchanged_rejection(workspace, before, result)
    assert _state(workspace)["tasks"][task_id]["retry_count"] == 0


def test_archived_chain_remains_read_only_after_cards_are_uninstalled(started):
    workspace, task_id, context = started
    state = _legacy_failed_chain(workspace, task_id)
    state["tasks"][task_id]["status"] = "completed"
    before = _save(workspace, state)
    for path in (workspace / "employees").glob("*.json"):
        path.unlink()
    historical = _invoke(workspace, "read", task_id=task_id, runtime_context=context)
    assert historical["success"] is True and historical["task_id"] == task_id
    assert historical["read_only"] is True and historical["business_success"] is False
    assert historical["independent_verified"] is False
    assert historical["validation_scope"] == "historical_evidence"
    assert historical["task"]["result_payload"] == {"source": "historical-receipt"}
    assert ledger_path(workspace).read_bytes() == before
    for action in ("restart", "leave", "reenter"):
        result = _invoke(workspace, action, task_id=task_id, runtime_context=context)
        _assert_unchanged_rejection(workspace, before, result)


@pytest.mark.parametrize("changed", ["owner", "tenant", "employee", "missing_authority"])
def test_historical_read_requires_original_owner_tenant_and_employee(
    started, trusted_actor, changed
):
    workspace, task_id, context = started
    employee = EMPLOYEES[0]
    expected = "continuity_run_unavailable"
    if changed in {"owner", "tenant"}:
        context = trusted_actor(user_id=24, tenant_id=18 if changed == "tenant" else 17).context
    elif changed == "employee":
        employee = EMPLOYEES[1]
    else:
        context, expected = {}, "tool_identity_required"
    before = ledger_path(workspace).read_bytes()
    result = _invoke(
        workspace,
        "read",
        task_id=task_id,
        runtime_context=context,
        employee=employee,
    )
    _assert_unchanged_rejection(workspace, before, result, expected)
    assert "historical-receipt" not in json.dumps(result)
