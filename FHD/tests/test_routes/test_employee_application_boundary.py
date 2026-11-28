"""Internal employee callers use application contracts; old imports stay compatible."""

import ast
from copy import deepcopy
from importlib import import_module
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.application.admin_control import employee_run as canonical
from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.fastapi_routes.admin_control.employee_backend import CanonicalEmployeeBackend

LEGACY_MODULE = "app.fastapi_routes.admin_control.employee_run"


@pytest.mark.parametrize(
    "module",
    [
        "app.fastapi_routes.admin_control.employee_backend",
        "app.fastapi_routes.admin_control.employee_execution",
        "app.fastapi_routes.xcmax_admin",
    ],
)
def test_internal_callers_do_not_import_legacy_employee_admission(module):
    path = Path(__file__).parents[2].joinpath(*module.split(".")).with_suffix(".py")
    imports = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            target = "." * node.level + (node.module or "")
            target = resolve_name(target, module.rpartition(".")[0])
            imports.add(target)
            imports.update(f"{target}.{alias.name}" for alias in node.names)
    assert LEGACY_MODULE not in imports, "Internal callers must use the application contract"


@pytest.mark.parametrize(
    "symbol",
    [
        "EmployeeBackend",
        "EmployeeRunner",
        "EmployeeWork",
        "employee_task_id",
        "execute_admitted_employee",
        "read_employee_receipt",
    ],
)
def test_compatibility_exports_preserve_application_identity(symbol):
    assert getattr(import_module(LEGACY_MODULE), symbol) is getattr(canonical, symbol)


@pytest.mark.parametrize("bound_mod", ["authorized-mod", ""])
def test_backend_deadline_receives_authoritative_scope_and_original_identity(
    monkeypatch, bound_mod
):
    context = {
        "user_id": 17,
        "tenant_id": 7,
        "mod_id": "context-mod",
        "workspace_root": "/workspace/employee",
        "_actor_authorization": {"role": "admin", "session_row_id": 29},
        "_mod_authorization": {"mod_id": bound_mod},
    }
    before = deepcopy(context)
    payload = {"value": 1, "session_id": "session-secret", "run_id": 41}
    work = canonical.EmployeeWork(
        "clerk",
        "observe effect",
        payload,
        17,
        7,
        "session-secret",
        context["workspace_root"],
        "same-request",
        context,
    )
    deadline = Mock(return_value={"success": True})
    local = Mock(return_value={"success": True, "summary": "stored effect"})
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_executor.execute_with_tool_deadline", deadline
    )
    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", local
    )

    assert CanonicalEmployeeBackend().execute(work, 41) == {"success": True}
    deadline.assert_called_once()
    invocation, step = deadline.call_args.args
    assert step.node_id == "41" and (step.tool_id, step.action) == ("employee", "execute")
    assert step.params["authorization"] == {
        "user_id": "17",
        "tenant_id": "7",
        "mod_id": bound_mod or "context-mod",
        "role": "admin",
        "workspace_root": "/workspace/employee",
    }
    assert step.params["input_sha256"] == canonical_hash({"value": 1})
    invocation.execute(step, runtime_context=deadline.call_args.kwargs["runtime_context"])
    local.assert_called_once()
    assert local.call_args.args == ("clerk", "observe effect", payload)
    assert local.call_args.kwargs["runtime_context"]["employee_run_id"] == 41
    assert local.call_args.kwargs["session_id"] == "session-secret"
    assert context == before
