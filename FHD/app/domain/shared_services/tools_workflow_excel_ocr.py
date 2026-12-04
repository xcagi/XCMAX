"""Excel 与 OCR 域工作流路由：Excel 分析/向量索引/OCR/导入。"""

from __future__ import annotations

import hashlib
import json
import logging

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _read_workbook_tool(tool_name: str, payload: dict, runtime_context: dict) -> dict:
    """Reuse workbook operations after opening each input under its durable owner."""
    from contextlib import ExitStack

    import pandas as pd

    from app.application.tools.workflow import _excel_io
    from app.application.tools.workflow_tools.excel_operations import WorkbookOperations

    arguments = dict(payload)
    keys = (
        ["file_path"]
        if tool_name == "excel_schema_understand"
        else (
            ["file_paths"] if arguments.get("action") == "join" else ["file_path_a", "file_path_b"]
        )
    )
    try:
        with ExitStack() as stack:
            for key in keys:
                values = arguments.get(key) if key == "file_paths" else [arguments.get(key)]
                if (
                    not isinstance(values, list)
                    or len(values) != (2 if key == "file_paths" else 1)
                    or any(not isinstance(value, str) or not value.strip() for value in values)
                ):
                    return {"success": False, "error_code": "spreadsheet_inputs_invalid"}
                if "_actor_authorization" in runtime_context:
                    from app.application.tools.workflow_spreadsheet_scope import (
                        workflow_file_snapshot,
                    )

                    snapshots = [
                        stack.enter_context(workflow_file_snapshot(value, runtime_context))
                        for value in values
                    ]
                    if any(
                        path.suffix not in {".xlsx", ".xls", ".xlsm", ".csv"} for path in snapshots
                    ):
                        raise PermissionError("文件类型不支持表格分析")
                    values = [str(path) for path in snapshots]
                arguments[key] = values if key == "file_paths" else values[0]
            result = WorkbookOperations(_excel_io(), pd.read_excel).join_compare(
                arguments, runtime_context.get("workspace_root")
            )
        if not isinstance(result, dict) or result.get("success") is False or result.get("error"):
            return {"success": False, "error_code": "spreadsheet_read_failed"}
        if result.get("action") != payload.get("action") or not any(
            key in result for key in ("row_count", "rows_with_value_changes")
        ):
            return {"success": False, "error_code": "spreadsheet_receipt_invalid"}
        return {"success": True, **result}
    except PermissionError as exc:
        return {"success": False, "error_code": "spreadsheet_access_denied", "message": str(exc)}
    except RECOVERABLE_ERRORS:
        logger.exception("registered workbook operation failed: %s", tool_name)
        return {"success": False, "error_code": "spreadsheet_read_failed"}


def _registered_router_excel_join_compare(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action not in {"join", "diff"}:
        return {"success": False, "error_code": "unknown_tool_action"}
    return _read_workbook_tool("excel_join_compare", {**params, "action": action}, runtime_context)


_EXCEL_READ_BATCH_MAX_FILES = 50
_EXCEL_READ_BATCH_DEFAULT_ROWS = 20
_EXCEL_READ_BATCH_MAX_ROWS = 200


def _split_read_paths(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _read_workbook_batch(payload: dict, runtime_context: dict) -> dict:
    """一次读取多个工作簿，返回逐文件预览与合并摘要。

    逐个文件的固定开销（子任务、事件、回执核验）远大于 Excel 解析本身；
    批量入口让一次调用覆盖整批文件，而不是让模型为每个文件各起一次执行。
    """
    paths = list(dict.fromkeys(_split_read_paths(payload.get("file_paths"))))
    if not paths:
        return {"success": False, "message": "file_paths 需要非空文件列表"}
    if len(paths) > _EXCEL_READ_BATCH_MAX_FILES:
        return {
            "success": False,
            "message": f"file_paths 最多 {_EXCEL_READ_BATCH_MAX_FILES} 个文件",
        }
    if payload.get("view", "table") != "table":
        return {"success": False, "message": "批量读取仅支持 view=table；原生视图请单文件读取"}
    try:
        max_rows = int(payload.get("max_rows") or _EXCEL_READ_BATCH_DEFAULT_ROWS)
    except (TypeError, ValueError):
        max_rows = _EXCEL_READ_BATCH_DEFAULT_ROWS
    max_rows = min(max(1, max_rows), _EXCEL_READ_BATCH_MAX_ROWS)
    shared = {
        key: value
        for key, value in payload.items()
        if key not in {"file_paths", "file_path", "offset", "max_rows"}
    }
    files: list[dict] = []
    for path in paths:
        result = _registered_router_excel_analysis(
            "read",
            {**shared, "file_path": path, "offset": 0, "max_rows": max_rows},
            runtime_context,
            "",
            "",
        )
        if not isinstance(result, dict) or result.get("success") is not True:
            failed = result if isinstance(result, dict) else {}
            files.append(
                {
                    "file_path": path,
                    "success": False,
                    "error": failed.get("error") or "read_failed",
                    "error_code": failed.get("error_code"),
                    "message": failed.get("message") or "",
                }
            )
            continue
        files.append(
            {
                "file_path": result.get("file_path") or path,
                "success": True,
                "sheet_name": result.get("sheet_name"),
                "header_row": result.get("header_row"),
                "row_count": result.get("row_count"),
                "returned_rows": result.get("returned_rows"),
                "columns": result.get("columns") or [],
                "records": result.get("records") or [],
                "has_more": bool(result.get("has_more")),
                **(
                    {"customer_hint": result["customer_hint"]}
                    if result.get("customer_hint")
                    else {}
                ),
            }
        )
    failed_count = sum(1 for item in files if not item["success"])
    summary = {
        "file_count": len(files),
        "succeeded_count": len(files) - failed_count,
        "failed_count": failed_count,
        "total_rows": sum(int(item.get("row_count") or 0) for item in files if item["success"]),
        "preview_rows_per_file": max_rows,
    }
    return {
        "success": failed_count == 0,
        "action": "read",
        "batch": True,
        **summary,
        "files": files,
        "data": {**summary, "files": files},
    }


def _registered_router_excel_analysis(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    """注册路由适配器；Excel 分析语义统一由 handle_excel_analysis 提供。"""
    payload = dict(params or {})
    payload["action"] = action
    if action == "read" and _split_read_paths(payload.get("file_paths")):
        return _read_workbook_batch(payload, runtime_context)
    if not str(payload.get("file_path") or "").strip():
        from app.domain.context.session_excel_context import excel_analysis_from_runtime

        excel_ctx = excel_analysis_from_runtime(runtime_context) or {}
        payload["file_path"] = str(excel_ctx.get("file_path") or "").strip()
    if not str(payload.get("file_path") or "").strip():
        return {"success": False, "message": "excel_analysis 缺少 file_path 参数"}
    if action == "query" and not payload.get("query_expression"):
        payload["question"] = str(payload.get("question") or user_message).strip()
    try:
        from app.application.tools.workflow import handle_excel_analysis

        if action == "export" and "_actor_authorization" in runtime_context:
            from app.application.tools.workflow_spreadsheet_scope import export_workflow_spreadsheet

            result = export_workflow_spreadsheet(payload, runtime_context, handle_excel_analysis)
        elif "_actor_authorization" in runtime_context and (
            (action == "read" and payload.get("view") in {"pages", "regions", "tables", "cells"})
            or ("table_id" in payload and action in {"read", "query", "aggregate", "statistics"})
        ):
            from app.mod_sdk.host_services import read_document_facts_page

            result = read_document_facts_page(payload, runtime_context)
        elif (action == "read" and payload.get("view") in {"pages", "regions", "tables"}) or (
            "table_id" in payload and action in {"read", "query", "aggregate", "statistics"}
        ):
            return {"success": False, "error_code": "document_access_denied", "status": "blocked"}
        elif (
            action in {"read", "structure", "query", "aggregate", "statistics"}
            and "_actor_authorization" in runtime_context
        ):
            from app.application.tools.workflow_spreadsheet_scope import (
                workflow_file_snapshot,
            )

            original = str(payload["file_path"])
            with workflow_file_snapshot(original, runtime_context) as snapshot:
                if snapshot.suffix not in {".xlsx", ".xls", ".xlsm", ".csv"}:
                    raise PermissionError("文件类型不支持表格分析")
                result = handle_excel_analysis({**payload, "file_path": str(snapshot)})
                if result.get("success") is True:
                    with snapshot.open("rb") as source:
                        result["source_sha256"] = hashlib.file_digest(source, "sha256").hexdigest()
            if isinstance(result, dict):
                result["file_path"] = original
                result.pop("resolved_path", None)
        else:
            result = handle_excel_analysis(
                payload, workspace_root=runtime_context.get("workspace_root")
            )
    except PermissionError as err:
        return {"success": False, "error_code": "spreadsheet_access_denied", "message": str(err)}
    except RECOVERABLE_ERRORS as err:
        logger.error("excel_analysis 执行失败: %s", err, exc_info=True)
        return {"success": False, "message": f"Excel 分析失败：{str(err)}"}
    if not isinstance(result, dict):
        return {"success": False, "message": str(result)}
    if (
        result.get("success")
        and action == "statistics"
        and ("expected_row_count" in params or "expected_totals" in params)
    ):
        from math import isclose

        mismatches = []
        if (
            "expected_row_count" in params
            and result.get("row_count") != params["expected_row_count"]
        ):
            mismatches.append("明细行数")
        summary = result.get("numeric_summary") or {}
        native_table = isinstance(result.get("data"), dict) and (
            result["data"].get("projection") == "native_coordinate_table"
        )
        for column, expected in (params.get("expected_totals") or {}).items():
            # Sales exports name the money column amount. Plans often say total_amount.
            summary_column = column
            if (
                summary_column not in summary
                and summary_column == "total_amount"
                and "amount" in summary
            ):
                summary_column = "amount"
            actual = summary.get(summary_column, {}).get("sum")
            if native_table and (type(actual) is int or type(expected) is int):
                equal = type(expected) in {int, float} and actual == expected
            else:
                equal = actual is not None and isclose(
                    float(actual), float(expected), rel_tol=1e-9, abs_tol=1e-9
                )
            if not equal:
                mismatches.append(str(column))
        result["verification"] = {"verified": not mismatches, "mismatches": mismatches}
        if mismatches:
            result.update(success=False, message="Excel 核验未通过：" + "、".join(mismatches))
    if not result.get("success") and "error" in result and "message" not in result:
        result["message"] = result["error"]
    # 失败结果也必须带 success，否则输出契约校验会把普通失败误判为结果未知。
    if "success" not in result:
        result["success"] = not bool(result.get("error"))
    if result.get("success") is True and not isinstance(result.get("data"), dict):
        result = {
            **result,
            "data": {
                "records": result.get("records") or [],
                "columns": result.get("columns") or [],
                "row_count": result.get("row_count"),
                "file_path": result.get("file_path"),
                # 导入等后续步骤要用占位符引用实际工作表与表头，必须出现在 data 中。
                "sheet_name": result.get("sheet_name"),
                "header_row": result.get("header_row"),
            },
        }
    if result.get("success") is True and result.get("source_sha256"):
        result["data"]["source"] = {
            "file": result["file_path"],
            "sha256": result["source_sha256"],
            "sheet": result.get("sheet_name"),
            "header_row": result.get("header_row"),
            **(result.get("source_rows") or {}),
        }
    result_data = result.get("data")
    budget = result_data.get("response_budget_bytes") if isinstance(result_data, dict) else None
    if (
        type(budget) is int
        and budget > 0
        and len(
            json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        )
        > budget
    ):
        # Statistics verification can add fields after the native host has
        # paged its result; that final registered envelope obeys the same cap.
        return {
            "success": False,
            "error_code": "document_response_budget_exceeded",
            "status": "blocked",
        }
    return result


def _registered_router_generate_office_document(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action != "execute":
        return {"success": False, "message": f"未知 generate_office_document action: {action}"}
    payload = dict(params or {})
    payload.setdefault("user_request", user_message)
    try:
        from app.application.tools.workflow_tools import adapters
        from app.application.tools.workflow_tools.documents import generate_office_document

        return generate_office_document(
            payload,
            adapters.generate_document,
            adapters.store_document,
            runtime_context=runtime_context,
        )
    except RECOVERABLE_ERRORS as err:
        logger.error("generate_office_document 执行失败: %s", err, exc_info=True)
        return {"success": False, "message": f"文档生成失败：{str(err)}"}


def _registered_router_excel_vector_index(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action == "list":
        from app.application import get_excel_vector_search_app_service

        return dict(get_excel_vector_search_app_service().list_indexes() or {})
    if action == "delete":
        from app.application import get_excel_vector_search_app_service

        result = dict(
            get_excel_vector_search_app_service().delete_index(index_id=str(params["index_id"]))
            or {}
        )
        if result.get("success") is not True:
            result.setdefault("http_status_code", 404)
        return result
    if action == "execute":
        file_path = str(params.get("file_path") or "").strip()
        if not file_path:
            return {"success": False, "message": "缺少 file_path"}
        index_name = str(params.get("index_name") or "").strip() or None
        index_id = str(params.get("index_id") or "").strip() or None
        try:
            from app.fastapi_routes.excel_vector import get_excel_vector_ingest_app_service

            result = get_excel_vector_ingest_app_service().ingest_excel(
                file_path=file_path, index_name=index_name, index_id=index_id
            )
        except RECOVERABLE_ERRORS as err:
            logger.error("excel_vector_index 执行失败: %s", err, exc_info=True)
            return {"success": False, "message": str(err), "error_code": "excel_vector_exception"}
        payload = dict(result or {})
        if payload.get("success") and payload.get("index_id"):
            payload["excel_vector_index_id"] = payload.get("index_id")
            payload["excel_index_id"] = payload.get("index_id")
        return payload
    if action == "query":
        index_id = str(params.get("index_id") or "").strip()
        query_text = str(params.get("query") or params.get("query_text") or "").strip()
        if not index_id:
            return {"success": False, "message": "缺少 index_id"}
        if not query_text:
            return {"success": False, "message": "缺少 query"}
        try:
            top_k = int(params.get("top_k", 5))
        except (TypeError, ValueError):
            top_k = 5
        try:
            from app.fastapi_routes.excel_vector import get_excel_vector_search_app_service

            return dict(
                get_excel_vector_search_app_service().query(
                    index_id=index_id, query_text=query_text, top_k=top_k
                )
                or {}
            )
        except RECOVERABLE_ERRORS as err:
            logger.error("excel_vector_index query 失败: %s", err, exc_info=True)
            return {"success": False, "message": str(err), "error_code": "excel_vector_exception"}
    return {"success": False, "message": f"未知 excel_vector_index action: {action}"}
