"""Shared real SQL history lifecycle for application tests."""

from tests.fixtures.backend_ci_isolation import dialogue_db as dialogue_db

pytest = __import__("pytest")


_EMPLOYEE_LIST_QUERY_NODE = (
    "test_tools_workflow_registered_branch_cov2.py::"
    "TestEmployeeRouter::test_list_query"
)


def _directory_employee(pack_id: str, label: str) -> dict:
    """Build a complete, deterministic employee-directory row for router tests."""
    return {
        "pack_id": pack_id,
        "label": label,
        "description": f"{label} test fixture",
        "area": "",
        "department": "",
        "enterprise_layer": "",
        "runtime_ok": True,
        "prompt_only": False,
        "runtime_kind": "direct_python",
        "handlers": ["direct_python"],
    }


@pytest.fixture(autouse=True)
def _isolate_employee_list_directory(request, monkeypatch):
    """Keep the employee-list branch test independent of installed packs and process caches."""
    if not request.node.nodeid.endswith(_EMPLOYEE_LIST_QUERY_NODE):
        yield
        return

    from app.mod_sdk import employee_directory

    employees = [
        _directory_employee("csv-full-read-employee", "CSV full read"),
        _directory_employee("excel-full-read-employee", "Excel full read"),
        _directory_employee("pdf-full-read-employee", "PDF full read"),
    ]

    def build_directory(*_args, **_kwargs) -> list[dict]:
        return [dict(row) for row in employees]

    monkeypatch.setattr(employee_directory, "build_employee_directory", build_directory)
    yield
