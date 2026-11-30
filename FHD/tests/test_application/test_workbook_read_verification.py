"""Independent real XLSX observations use existing read ports, never tools/models."""

from __future__ import annotations

import copy
import hashlib
from datetime import timedelta
from types import SimpleNamespace

import pytest
from openpyxl import Workbook
from sqlalchemy import event

from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.db.models.elt import EltUpload
from app.db.models.user import User
from app.infrastructure.tenant_scope import tenant_scope
from app.utils.time import utc_now_naive
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_verification_readback import invocation


@pytest.fixture
def workbook_source(trusted_actor, monkeypatch, tmp_path, local_tools):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(
        role="admin",
        permissions=[
            "tool.excel_analysis." + action
            for action in ("read", "query", "statistics", "structure", "aggregate")
        ],
    )
    actor.context["attachment_upload_ids"] = ["original-workbook"]
    root = tmp_path / "elt" / "uploads" / str(actor.tenant_id) / str(actor.user_id)
    root.mkdir(parents=True)
    path = root / "original-workbook.xlsx"
    workbook = Workbook()
    workbook.active.title = "Sales"
    for row in (["customer", "amount", "quantity"], ["Alpha", 120, 2], ["Beta", 80, 3]):
        workbook.active.append(row)
    workbook.create_sheet("Audit").sheet_state = "hidden"
    workbook["Audit"]["A1"] = "=1+1"
    workbook.save(path)
    workbook.close()
    body = path.read_bytes()
    digest = hashlib.sha256(body).hexdigest()
    with tenant_scope(actor.tenant_id), actor.factory.begin() as db:
        db.add(
            EltUpload(
                id="original-workbook",
                tenant_id=actor.tenant_id,
                owner_user_id=actor.user_id,
                file_name="sales.xlsx",
                suffix=".xlsx",
                storage_path=str(path),
                size_bytes=len(body),
                sha256=digest,
                expires_at=utc_now_naive() + timedelta(hours=1),
            )
        )
    # Deterministic requests must never activate either model route, even if
    # a verifier later tries to infer a different header or translate a query.
    monkeypatch.setattr(
        "app.application.tools.workflow_tools.excel_analysis.auto_header_row",
        lambda *a, **kw: pytest.fail("verification invoked header inference"),
    )
    monkeypatch.setattr(
        "app.infrastructure.excel.pandas_translator.LLMPandasTranslator.translate",
        lambda *a, **kw: pytest.fail("verification invoked a query model"),
    )
    return SimpleNamespace(actor=actor, path=path, digest=digest)


def original_observation(source, action, params, monkeypatch):
    from app.domain.shared_services import tools_workflow_excel_ocr

    case = invocation(
        source.actor,
        "excel_analysis",
        action,
        {"file_path": "original-workbook", **params},
    )
    freeze_verification_contract(
        case.run, case.step, case.call, get_tool_action_spec("excel_analysis", action), case.context
    )
    with tenant_scope(source.actor.tenant_id):
        output = tools_workflow_excel_ocr._registered_router_excel_analysis(
            action, case.step.params, case.context, "admin", ""
        )
    assert output["success"] is True, output
    monkeypatch.setattr(
        tools_workflow_excel_ocr,
        "_registered_router_excel_analysis",
        lambda *a, **kw: pytest.fail("verification redispatched the producing tool"),
    )
    monkeypatch.setattr(
        "app.application.tools.workflow.handle_excel_analysis",
        lambda *a, **kw: pytest.fail("verification used the tool workflow facade"),
    )
    return case, output


def verify_observation(case, output, actor):
    case.step.status = case.call.status = "completed"
    case.step.output, case.call.output = copy.deepcopy(output), copy.deepcopy(output)
    bind_execution_receipt(case.call)
    writes = []

    def observe(_connection, _cursor, statement, _params, _context, _many):
        if statement.split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    engine = actor.factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", observe)
    try:
        report = verify_step_result(
            run=case.run, step=case.step, call=case.call, context=case.context
        )
        assert writes == []
        return report
    finally:
        event.remove(engine, "before_cursor_execute", observe)


@pytest.mark.parametrize(
    "action,params",
    [
        ("read", {}),
        ("read", {"view": "cells", "sheet_name": "Sales", "max_rows": 3}),
        ("read", {"view": "sheets", "max_rows": 1}),
        ("query", {"header_row": 1, "query_expression": "amount >= 100"}),
        ("structure", {"header_row": 1}),
        ("statistics", {"header_row": 1}),
        (
            "statistics",
            {"header_row": 1, "expected_row_count": 2, "expected_totals": {"amount": 200}},
        ),
        ("aggregate", {"header_row": 1, "metrics": [{"column": "amount", "op": "sum"}]}),
        (
            "aggregate",
            {"header_row": 0, "metrics": [{"column": "B", "op": "sum", "cell_range": "B2:B3"}]},
        ),
    ],
)
def test_original_xlsx_deterministic_results_are_recomputed_without_dispatch_or_models(
    workbook_source, monkeypatch, action, params
):
    case, output = original_observation(workbook_source, action, params, monkeypatch)
    report = verify_observation(case, output, workbook_source.actor)
    assert report["status"] == "verified", report
    evidence = report["checks"][0]["evidence"]
    assert evidence["source_sha256"] == workbook_source.digest
    assert evidence["verified_fields"] == sorted(output)
    assert evidence["verification_scope"] == "complete_returned_result"


@pytest.mark.parametrize("fault", ["changed_bytes", "extra_summary", "changed_value", "revoked"])
def test_xlsx_evidence_rejects_changed_bytes_unchecked_claims_and_revoked_owner(
    workbook_source, monkeypatch, fault
):
    source = workbook_source
    case, output = original_observation(source, "read", {}, monkeypatch)
    if fault == "changed_bytes":
        source.path.write_bytes(b"different bytes at the original path")
    elif fault == "extra_summary":
        output["summary"] = "Every invoice has been paid in full"
    elif fault == "changed_value":
        output["records"][0]["amount"] = 999
        output["data"]["records"][0]["amount"] = 999
    elif fault == "revoked":
        with source.actor.factory.begin() as db:
            db.get(User, source.actor.user_id).is_active = False
    report = verify_observation(case, output, source.actor)
    assert report["accepted"] is False, report
    assert report["status"] in {"failed", "inconclusive"}


@pytest.mark.parametrize(
    "action,params",
    [
        ("query", {"header_row": 1, "question": "What is the total amount?"}),
        ("statistics", {}),
        ("aggregate", {"metrics": [{"column": "amount", "op": "sum"}]}),
    ],
)
def test_model_dependent_workbook_semantics_are_inconclusive_without_new_model_calls(
    workbook_source, action, params
):
    case = invocation(
        workbook_source.actor,
        "excel_analysis",
        action,
        {"file_path": "original-workbook", **params},
    )
    freeze_verification_contract(
        case.run, case.step, case.call, get_tool_action_spec("excel_analysis", action), case.context
    )
    report = verify_observation(case, {"success": True, "data": {}}, workbook_source.actor)
    assert report["accepted"] is False
    assert report["code"] == "workbook_semantic_verification_required"
