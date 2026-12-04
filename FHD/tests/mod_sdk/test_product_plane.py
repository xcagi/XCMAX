from __future__ import annotations

from app.mod_sdk.product_plane import (
    automatic_employee_runtime_enabled,
    employee_execution_block_reason,
    employee_pack_allowed_in_runtime,
)


def test_enterprise_client_blocks_control_plane_employees(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    manifest = {
        "id": "daily-orchestrator",
        "employee_config_v2": {"identity": {"owner": "admin", "area": "platform-core"}},
    }

    assert automatic_employee_runtime_enabled() is False
    assert employee_pack_allowed_in_runtime("daily-orchestrator", manifest) is False
    assert employee_execution_block_reason("daily-orchestrator", manifest)


def test_non_enterprise_runtime_keeps_control_plane_available(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")

    assert automatic_employee_runtime_enabled() is True
    assert employee_pack_allowed_in_runtime("daily-orchestrator", {"id": "daily-orchestrator"})


def test_duty_roster_admin_packs_are_control_plane(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    from app.mod_sdk.product_plane import is_control_plane_employee

    # duty_roster 的管理端编制员工（无 owner/area 字段）也必须被拦截。
    assert is_control_plane_employee("top-architect", {"id": "top-architect"}) is True
    assert is_control_plane_employee("ecosystem-partner-onboard-officer", {}) is True
    # 企业执行平面员工保持可用。
    assert is_control_plane_employee("excel-generate-employee", {}) is False

    assert employee_pack_allowed_in_runtime("top-architect", {}) is False
    assert employee_pack_allowed_in_runtime("excel-generate-employee", {}) is True


def test_missing_duty_roster_cannot_admit_an_old_management_pack(monkeypatch):
    from app.mod_sdk import duty_roster

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setattr(duty_roster, "all_planned_duty_employee_ids", lambda: frozenset())
    assert employee_pack_allowed_in_runtime("top-architect", {}) is False
    assert employee_execution_block_reason("top-architect", {})
    # A temporarily missing roster is not cached as permission to execute.
    monkeypatch.setattr(
        duty_roster, "all_planned_duty_employee_ids", lambda: frozenset({"top-architect"})
    )
    assert employee_pack_allowed_in_runtime("top-architect", {}) is False
    assert employee_pack_allowed_in_runtime("excel-generate-employee", {}) is True
