"""发货流程产物作为 excel_analysis 输入的租户内回读。"""

from __future__ import annotations

import pytest

from app.application.tools.workflow_spreadsheet_scope import (
    _shipment_output_file,
    workflow_file_snapshot,
)
from app.infrastructure.auth.agent_mod_scope import _bound_actor
from app.infrastructure.tenant_scope import tenant_scope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def permitted_actor(trusted_actor):
    return _bound_actor(trusted_actor(role="user", permissions=["shipment.view"]).context)


@pytest.fixture
def origin(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.application.tools.workflow_spreadsheet_scope.get_app_data_dir",
        lambda: str(tmp_path),
    )
    root = tmp_path / "tenants" / "7" / "shipment_outputs"
    root.mkdir(parents=True)
    return root


def test_bare_name_reads_tenant_shipment_output(origin, permitted_actor):
    target = origin / "发货单_26-12-00002A.xlsx"
    target.write_bytes(b"xlsx-bytes")
    content, suffix = _shipment_output_file(
        "发货单_26-12-00002A.xlsx", {"tenant_id": 7}, permitted_actor
    )
    assert content == b"xlsx-bytes"
    assert suffix == ".xlsx"


def test_absolute_path_within_tenant_dir_is_readable(origin, permitted_actor):
    target = origin / "发货单.xlsx"
    target.write_bytes(b"data")
    content, _ = _shipment_output_file(str(target), {"tenant_id": "7"}, permitted_actor)
    assert content == b"data"


def test_path_outside_tenant_dir_is_rejected(origin, tmp_path, permitted_actor):
    outside = tmp_path / "secret.xlsx"
    outside.write_bytes(b"secret")
    assert _shipment_output_file(str(outside), {"tenant_id": 7}, permitted_actor) is None
    assert _shipment_output_file("../secret.xlsx", {"tenant_id": 7}, permitted_actor) is None


def test_backslash_and_missing_tenant_rejected(origin, permitted_actor):
    (origin / "a.xlsx").write_bytes(b"a")
    assert _shipment_output_file(r"sub\\a.xlsx", {"tenant_id": 7}, permitted_actor) is None
    assert _shipment_output_file("a.xlsx", {}, permitted_actor) is None
    assert _shipment_output_file("a.xlsx", {"tenant_id": "not-a-number"}, permitted_actor) is None


def test_unsupported_suffix_rejected(origin, permitted_actor):
    (origin / "note.txt").write_bytes(b"text")
    assert _shipment_output_file("note.txt", {"tenant_id": 7}, permitted_actor) is None


def test_oversized_file_rejected(origin, monkeypatch, permitted_actor):
    from app.application import excel_export_limits

    monkeypatch.setattr(excel_export_limits, "MAX_EXPORT_INPUT_BYTES", 4)
    (origin / "big.xlsx").write_bytes(b"0123456789")
    assert _shipment_output_file("big.xlsx", {"tenant_id": 7}, permitted_actor) is None


def test_excel_permission_alone_cannot_read_shipments(origin, trusted_actor):
    report = origin / "shipment.csv"
    report.write_text("customer,quantity\nsynthetic,2\n")
    actor = trusted_actor(role="user", permissions=["tool.excel_analysis.read"])
    with tenant_scope(actor.tenant_id):
        with pytest.raises(PermissionError), workflow_file_snapshot(report.name, actor.context):
            pytest.fail("shipment file was disclosed to an Excel-only actor")
