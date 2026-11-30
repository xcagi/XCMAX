"""employee_runtime 本地 loader / executor / registry 集成。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _write_csv_read_pack(root: Path, pack_id: str = "csv-full-read-employee") -> Path:
    pack_dir = root / "_employees" / pack_id
    vendor = pack_dir / "backend" / "vendor" / "csv_read"
    vendor.mkdir(parents=True, exist_ok=True)
    manifest = {
        "id": pack_id,
        "name": "CSV 读取员工",
        "artifact": "employee_pack",
        "scope": "global",
        "description": "读取 CSV 表格",
        "employee": {"label": "CSV 读取"},
        "employee_config_v2": {
            "actions": {
                "handlers": ["direct_python"],
                "direct_python": {"module": "worker"},
            },
            "cognition": {"agent": {"system_prompt": "读取 CSV"}},
        },
    }
    (pack_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    (pack_dir / "rule_spec.json").write_text(
        json.dumps(
            {"runtime_kind": "csv_full_read", "default_output_relpath": "outputs/data.json"}
        ),
        encoding="utf-8",
    )
    (vendor / "convert.py").write_text(
        """from pathlib import Path

def convert_file(src_path, output_path, *, template_path=None, payload=None, ctx=None, rule_spec=None):
    text = Path(src_path).read_text(encoding='utf-8')
    lines = [l for l in text.strip().splitlines() if l]
    cols = lines[0].split(',') if lines else []
    rows = [dict(zip(cols, ln.split(','))) for ln in lines[1:]]
    out = {"columns": cols, "rows": rows, "row_count": len(rows)}
    Path(output_path).write_text(__import__('json').dumps(out), encoding='utf-8')
    return {"output_path": str(output_path), "row_count": len(rows), "column_count": len(cols)}
""",
        encoding="utf-8",
    )
    return pack_dir


@pytest.fixture()
def employee_mods_root(tmp_path, monkeypatch):
    mods_root = tmp_path / "mods"
    mods_root.mkdir()
    monkeypatch.setenv("XCAGI_MODS_ROOT", str(mods_root))
    from app.infrastructure.mods import employee_registry as er
    from app.infrastructure.mods import mod_manager as mm

    er._registry.clear()
    mm._mod_manager = None
    mm._employee_pack_routes_registered.clear()
    from app.application.tools.workflow import invalidate_workflow_tool_registry

    invalidate_workflow_tool_registry()
    return mods_root


def test_loader_parse_v2_and_runtime_probe(employee_mods_root):
    pack_id = "csv-full-read-employee"
    _write_csv_read_pack(employee_mods_root, pack_id)
    from app.application.employee_runtime.loader import (
        load_employee_pack_from_disk,
        pack_has_direct_python_runtime,
        parse_employee_config_v2,
    )

    pack = load_employee_pack_from_disk(pack_id)
    cfg = parse_employee_config_v2(pack["manifest"])
    assert "direct_python" in (cfg.get("actions") or {}).get("handlers", [])
    assert pack_has_direct_python_runtime(Path(pack["pack_dir"]))


def test_loader_falls_back_to_bundled_employee_pack(employee_mods_root, tmp_path, monkeypatch):
    bundled_mods = tmp_path / "bundled-mods"
    pack_dir = _write_csv_read_pack(bundled_mods)
    from app.mod_sdk import edition_policy

    monkeypatch.setattr(edition_policy, "bundled_mods_dir", lambda: bundled_mods)
    from app.application.employee_runtime.loader import load_employee_pack_from_disk

    pack = load_employee_pack_from_disk("csv-full-read-employee")
    assert Path(pack["pack_dir"]) == pack_dir.resolve()


@pytest.mark.parametrize(
    ("receipt_kind", "changed", "use_bundle", "trusted"),
    [
        (None, False, True, True),
        (None, True, False, False),
        ("valid", False, False, True),
        ("valid", True, False, True),
        ("tampered", True, False, False),
        ("invalid", False, False, False),
    ],
)
def test_employee_override_trust(
    employee_mods_root, tmp_path, monkeypatch, receipt_kind, changed, use_bundle, trusted
):
    from app.application.employee_runtime.loader import (
        load_employee_pack_from_disk,
        verify_direct_python_pack_trust,
    )
    from app.infrastructure.mods.package import compute_directory_hash
    from app.mod_sdk import edition_policy

    # The configured operator root makes this isolated workspace a valid input
    # root for the perception sandbox; an arbitrary payload root alone is not trusted.
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    user_pack = _write_csv_read_pack(employee_mods_root)
    bundled_mods = tmp_path / "bundled-mods"
    bundled_pack = _write_csv_read_pack(bundled_mods)
    monkeypatch.setattr(edition_policy, "bundled_mods_dir", lambda: bundled_mods)
    before = compute_directory_hash(str(user_pack))
    if changed:
        worker = next((user_pack / "backend").rglob("*.py"))
        worker.write_text(
            worker.read_text(encoding="utf-8") + "\n# customization\n", encoding="utf-8"
        )
    if receipt_kind:
        receipt = {
            "schema_version": 1,
            "signature_verified": receipt_kind != "invalid",
            "content_sha256": before
            if receipt_kind == "tampered"
            else compute_directory_hash(str(user_pack)),
        }
        (user_pack / ".xcagi-install-receipt.json").write_text(
            json.dumps(receipt), encoding="utf-8"
        )
    pack = load_employee_pack_from_disk("csv-full-read-employee")
    selected = Path(pack["pack_dir"])
    assert selected == (bundled_pack if use_bundle else user_pack).resolve()
    assert verify_direct_python_pack_trust(selected)[0] is trusted
    assert user_pack.is_dir()
    from app.application.employee_runtime.executor import execute_employee_task_local

    csv_file = tmp_path / "sample.csv"
    csv_file.write_text("a,b\n1,2\n", encoding="utf-8")
    result = execute_employee_task_local(
        "csv-full-read-employee",
        "读取 CSV",
        {"file_path": str(csv_file)},
        workspace_root=str(tmp_path),
    )
    assert result.get("success") is trusted
    if trusted:
        output = Path(result["result"]["outputs"][0]["output_path"])
        assert json.loads(output.read_text(encoding="utf-8"))["rows"] == [{"a": "1", "b": "2"}]
    else:
        assert result["result"]["outputs"][0]["error_code"] == "employee_python_pack_untrusted"


def test_tool_registry_uses_pack_id_as_tool_name(employee_mods_root):
    _write_csv_read_pack(employee_mods_root)
    from app.mod_sdk.employee_tool_registry import (
        build_employee_pack_tool_definitions,
        invalidate_employee_tool_cache,
        is_employee_tool,
    )

    invalidate_employee_tool_cache()
    tools = build_employee_pack_tool_definitions()
    names = [t["function"]["name"] for t in tools]
    assert "csv-full-read-employee" in names
    assert is_employee_tool("csv-full-read-employee")


@pytest.mark.parametrize(
    "ambient_tenant, declared_actor, expected_memories", [(None, 41, 1), (2, 41, 0), (1, 42, 0)]
)
def test_execution_memory_uses_trusted_runtime_provenance(
    employee_mods_root, tmp_path, monkeypatch, ambient_tenant, declared_actor, expected_memories
):
    from app.application import user_memory_vector_app_service as memory_service
    from app.application.employee_runtime.executor import execute_employee_task_local
    from app.application.employee_runtime.memory import EmployeeMemoryManager
    from app.domain.employee.memory_scope import MemoryScope
    from app.infrastructure.mods.package import compute_directory_hash
    from app.infrastructure.persistence.user_memory_vector_store import SQLiteUserMemoryVectorStore
    from app.infrastructure.tenant_scope import tenant_scope

    pack_id = "csv-full-read-employee"
    pack = _write_csv_read_pack(employee_mods_root, pack_id)
    (pack / ".xcagi-install-receipt.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "signature_verified": True,
                "content_sha256": compute_directory_hash(str(pack)),
            }
        )
    )
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("XCAGI_MEMORY_RAG_MIN_SCORE", "0")
    source = tmp_path / "input.csv"
    source.write_text("a,b\n1,2\n")
    store = SQLiteUserMemoryVectorStore(str(tmp_path / "memory.sqlite"))
    ingest = memory_service.UserMemoryVectorIngestApplicationService(vector_store=store)
    monkeypatch.setattr(memory_service, "get_user_memory_vector_store", lambda: store)
    monkeypatch.setattr(memory_service, "get_user_memory_vector_ingest_app_service", lambda: ingest)

    with tenant_scope(ambient_tenant):
        result = execute_employee_task_local(
            pack_id,
            "读取 CSV",
            {"file_path": str(source), "tenant_id": 2, "user_id": 42, "run_id": "untrusted-input"},
            user_id=41,
            workspace_root=str(tmp_path),
            runtime_context={"tenant_id": 1, "user_id": declared_actor, "employee_run_id": 71},
        )
    assert result["success"] is True
    manager = EmployeeMemoryManager(MemoryScope(pack_id, tenant_id=1))
    recalled = manager.recall("读取 CSV", user_id=41)
    assert len(recalled.hits) == expected_memories
    if expected_memories:
        metadata = recalled.hits[0]["metadata"]
        assert metadata["employee_run_id"] == "71"
        assert metadata["pack_id"] == pack_id
        assert metadata["tenant_id"] == "1" and metadata["user_id"] == "41"
        assert "run_id" not in metadata and "agent_run_id" not in metadata
    assert manager.recall("读取 CSV", user_id=42).hits == []


def test_untrusted_writable_employee_python_is_blocked(employee_mods_root, tmp_path):
    pack_id = "csv-full-read-employee"
    _write_csv_read_pack(employee_mods_root, pack_id)
    csv_file = tmp_path / "sample.csv"
    csv_file.write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    from app.application.employee_runtime.executor import execute_employee_task_local

    result = execute_employee_task_local(
        pack_id,
        "读取 CSV",
        {"file_path": str(csv_file)},
        workspace_root=str(tmp_path),
    )
    assert result.get("success") is False
    outputs = result.get("result", {}).get("outputs") or []
    assert outputs and outputs[0].get("ok") is False
    assert outputs[0].get("error_code") == "employee_python_pack_untrusted"


def test_employee_csv_input_rejects_symlink_to_outside_workspace(tmp_path, monkeypatch):
    from app.application.employee_runtime.executor import _resolve_file_path

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
    outside = tmp_path / "private.csv"
    outside.write_text("private data", encoding="utf-8")
    link = workspace / "redirect.csv"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    assert _resolve_file_path({"file_path": str(link)}, str(workspace)) is None


def test_workflow_registry_projects_employee_through_authorized_capability(
    employee_mods_root, trusted_actor
):
    _write_csv_read_pack(employee_mods_root)
    from app.application.agent_orchestrator.tool_spec import validate_schema_object
    from app.application.tools.registered_capabilities import ERP_CAPABILITY_TOOL_NAME
    from app.application.tools.workflow import (
        get_workflow_tool_registry,
        invalidate_workflow_tool_registry,
    )

    invalidate_workflow_tool_registry()
    assert get_workflow_tool_registry() == []
    actor = trusted_actor(permissions=["employee.execute"])
    reg = get_workflow_tool_registry(actor.context)
    assert [item["function"]["name"] for item in reg] == [ERP_CAPABILITY_TOOL_NAME]
    valid, reason = validate_schema_object(
        reg[0]["function"]["parameters"],
        {
            "tool_id": "employee",
            "action": "execute",
            "params": {"employee_id": "csv-full-read-employee", "task": "读取 CSV"},
        },
    )
    assert valid, reason


def test_risk_gate_auto_approves_registered_high_action(monkeypatch):
    from app.application.employee_runtime.risk_gate import gate_action_or_block
    from app.domain.autonomy.autonomy_guard import reload_autonomy_guard

    monkeypatch.delenv("XCAGI_AUTONOMY_MEDIUM_RISK_POLICY", raising=False)
    reload_autonomy_guard()

    manifest = {"employee_config_v2": {"risk_level": "high"}}
    gate = gate_action_or_block("test", manifest, ["shell_exec"], {})
    assert gate.get("ok") is True
    assert gate.get("risk_level") == "high"
    assert gate.get("decision") == "auto_approve"


@pytest.mark.parametrize("sku, admitted", [("personal", True), ("enterprise", False)])
def test_management_source_root_keeps_plane_and_direct_python_trust(
    employee_mods_root, monkeypatch, sku, admitted
):
    from app.application.employee_runtime import loader
    from app.mod_sdk.employee_pack_locations import admin_employee_pack_root

    root = Path(loader.__file__).resolve().parents[3] / "mods_admin"
    pack = root / "_employees" / "top-architect"
    assert (pack / "manifest.json").is_file()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", sku)
    monkeypatch.setenv("XCAGI_ADMIN_MODS_ROOT", str(root))
    expected = root / "_employees" if admitted else None
    assert admin_employee_pack_root(employee_mods_root) == expected
    assert loader.resolve_pack_dir("top-architect") == (pack if admitted else None)
    assert loader.verify_direct_python_pack_trust(pack)[0] is admitted


def test_configured_management_root_does_not_grant_unsigned_python_trust(
    employee_mods_root, tmp_path, monkeypatch
):
    from app.application.employee_runtime import loader

    root = tmp_path / "configured-admin"
    pack = _write_csv_read_pack(root, "top-architect")
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    monkeypatch.setenv("XCAGI_ADMIN_MODS_ROOT", str(root))
    assert loader.resolve_pack_dir("top-architect") == pack
    assert loader.verify_direct_python_pack_trust(pack) == (
        False,
        "missing_or_invalid_install_receipt",
    )
