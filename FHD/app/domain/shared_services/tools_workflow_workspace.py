"""工作台域工作流路由：模板预览/打印/打印机/设置/员工。"""

from __future__ import annotations

import logging
from typing import Any, cast

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _registered_router_desktop_automation(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.application.computer_use import COMPUTER_ACTIONS, invoke_computer_use
    from app.desktop_automation.service import get_desktop_automation_service

    if action in COMPUTER_ACTIONS:
        return invoke_computer_use(action, params, runtime_context)
    if not runtime_context.get("user_id"):
        return {"success": False, "message": "桌面动作需要已登录账号"}
    svc = get_desktop_automation_service()
    if action == "list":
        return {"success": True, "data": {"profiles": svc.list_profiles()}}
    result = svc.run_workflow(str(params.get("app_id") or ""), action)
    message = "应用正在运行" if result.get("running") else "应用未运行"
    if action == "open_app":
        message = "应用已打开" if result.get("success") else "应用未能打开"
    return {**result, "message": result.get("error") or message}


def _match_template_requirement(
    payload: dict[str, Any], params: dict, user_message: str, action: str
) -> dict[str, Any]:
    """用户说“用某某模板”时，让模型在模板库里挑最匹配的一个；不可用时保持原样。"""
    requirement = str(params.get("query") or params.get("requirement") or "").strip()
    if not requirement and action == "query":
        requirement = str(user_message or "").strip()
    templates = payload.get("templates")
    if not requirement or not isinstance(templates, list) or not templates:
        return payload
    from app.application.template_ai import rank_templates

    picked = rank_templates(requirement=requirement, candidates=templates[:30])
    if not picked:
        return payload
    payload["matched"] = {
        **picked["template"],
        "match_confidence": picked["confidence"],
        "match_reason": picked["reason"],
    }
    return payload


def _registered_router_template_preview(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action == "view":
        return {"success": True, "redirect": "/console?view=template-preview"}
    from app.application import get_template_app_service

    svc = get_template_app_service()
    tenant_raw = runtime_context.get("tenant_id")
    tenant_id = int(str(tenant_raw)) if str(tenant_raw or "").isdigit() else None
    if action in ("list", "query"):
        # 规划器在后台执行时没有请求上下文，必须显式带入租户，否则模板库 fail-closed。
        result = svc.get_templates(tenant_id=tenant_id)
        if isinstance(result, dict):
            templates = result.get("templates")
            payload = {
                **result,
                "success": True,
                "templates": templates if isinstance(templates, list) else [],
                "count": len(templates) if isinstance(templates, list) else 0,
            }
        else:
            templates = list(result or [])
            payload = {
                "success": True,
                "data": templates,
                "templates": templates,
                "count": len(templates),
            }
        return _match_template_requirement(payload, params, user_message, action)
    if action == "create":
        import json
        import re
        import uuid
        from datetime import datetime

        from app.application.template_app_service import persist_workflow_preview_template
        from app.domain.shared_services.document_templates_service import (
            _ensure_template_tables_ready,
            _infer_business_scope,
            _validate_required_terms,
        )

        excel_analysis = params.get("excel_analysis")
        if not isinstance(excel_analysis, dict):
            excel_analysis = runtime_context.get("excel_analysis")
        if not isinstance(excel_analysis, dict):
            fallback_ctx = runtime_context.get("last_excel_analysis_context")
            if isinstance(fallback_ctx, dict):
                excel_analysis = (
                    fallback_ctx.get("result")
                    if isinstance(fallback_ctx.get("result"), dict)
                    else fallback_ctx
                )
        excel_analysis = excel_analysis if isinstance(excel_analysis, dict) else {}
        sheets = excel_analysis.get("sheets")
        if not isinstance(sheets, list):
            preview_data = (
                excel_analysis.get("preview_data")
                if isinstance(excel_analysis.get("preview_data"), dict)
                else {}
            )
            if not isinstance(preview_data, dict):
                preview_data = {}
            sheets = (
                preview_data.get("all_sheets")
                if isinstance(preview_data.get("all_sheets"), list)
                else []
            )
        sheet_index = params.get("sheet_index")
        sheet_name = str(params.get("sheet_name") or "").strip()
        if sheet_index is None:
            text_message = str(params.get("order_text") or runtime_context.get("message") or "")
            m = re.search("第\\s*(\\d+)\\s*(个)?\\s*(sheet|表)", text_message, flags=re.I)
            if m:
                try:
                    sheet_index = int(m.group(1))
                except RECOVERABLE_ERRORS:
                    sheet_index = None
        selected_sheet = None
        if isinstance(sheet_index, int) and sheet_index > 0:
            for s in sheets or []:
                if int(s.get("sheet_index") or 0) == sheet_index:
                    selected_sheet = s
                    break
        if selected_sheet is None and sheet_name:
            for s in sheets or []:
                if str(s.get("sheet_name") or "").strip() == sheet_name:
                    selected_sheet = s
                    break
        if selected_sheet is None and sheets:
            selected_sheet = sheets[0]
        if not selected_sheet:
            return {"success": False, "message": "未找到可用的 sheet 分析结果，请先执行分析Excel。"}
        picked_sheet_name = str(selected_sheet.get("sheet_name") or "").strip() or "Sheet1"
        template_name = str(params.get("name") or params.get("template_name") or "").strip()
        if not template_name:
            template_name = f"{picked_sheet_name}-模板"
        fields = (
            selected_sheet.get("fields") if isinstance(selected_sheet.get("fields"), list) else []
        )
        preview_data = {
            "sheet_name": picked_sheet_name,
            "selected_sheet_name": picked_sheet_name,
            "sample_rows": (
                selected_sheet.get("sample_rows")
                if isinstance(selected_sheet.get("sample_rows"), list)
                else []
            ),
            "grid_preview": (
                selected_sheet.get("grid_preview")
                if isinstance(selected_sheet.get("grid_preview"), dict)
                else {}
            ),
            "grid_style_cache": (
                selected_sheet.get("style_cache")
                if isinstance(selected_sheet.get("style_cache"), dict)
                else {}
            ),
        }
        template_type = str(params.get("template_type") or "Excel").strip()
        business_scope = str(
            params.get("business_scope") or _infer_business_scope(template_type) or ""
        ).strip()
        source = str(params.get("source") or "ai-natural-language").strip() or "ai-natural-language"
        file_path = (
            str(params.get("file_path") or excel_analysis.get("file_path") or "").strip() or None
        )
        if business_scope:
            valid, missing_terms = _validate_required_terms({}, fields, business_scope)
            if not valid:
                return {
                    "success": False,
                    "message": "必填字段未匹配，不能保存模板",
                    "business_scope": business_scope,
                    "missing_terms": missing_terms,
                }
        analyzed_data = {
            "category": "excel",
            "source": source,
            "business_scope": business_scope,
            "fields": fields,
            "preview_data": preview_data,
        }
        editable_config = fields
        business_rules = {
            "business_scope": business_scope,
            "source": source,
            "selected_sheet_name": picked_sheet_name,
        }
        _ensure_template_tables_ready()
        template_key = (
            f"TPL_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8].upper()}"
        )
        saved = persist_workflow_preview_template(
            {
                "template_key": template_key,
                "template_name": template_name,
                "template_type": template_type,
                "original_file_path": file_path,
                "analyzed_data": json.dumps(analyzed_data, ensure_ascii=False),
                "editable_config": json.dumps(editable_config, ensure_ascii=False),
                "zone_config": json.dumps({}, ensure_ascii=False),
                "merged_cells_config": json.dumps({}, ensure_ascii=False),
                "style_config": json.dumps({}, ensure_ascii=False),
                "business_rules": json.dumps(business_rules, ensure_ascii=False),
                "is_active": 1,
            }
        )
        if not saved["success"]:
            return saved
        template_id = saved["template_id"]
        return {
            "success": True,
            "message": "已按指定 sheet 加入模板库",
            "template": {
                "id": f"db:{template_id}",
                "db_id": template_id,
                "name": template_name,
                "template_type": template_type,
                "business_scope": business_scope,
                "source": source,
                "fields": fields,
                "preview_data": preview_data,
            },
        }
    return {"success": False, "message": f"未注册的 template_preview 动作: {action}"}


def _registered_router_print(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action == "submit_label_job":
        from app.application.label_job_service import submit_agent_label_job

        return submit_agent_label_job(params, runtime_context)
    if action == "workflow_label_dispatch":
        from app.application.print_app_service import get_print_application_service

        model_number = str(params.get("model_number") or "").strip()
        if not model_number:
            return {"success": False, "message": "model_number 不能为空"}
        quantity = max(1, min(100, int(params.get("quantity") or 1)))
        product_name = model_number
        specification: str | None = None
        unit = "个"
        try:
            from app.application import get_product_app_service

            products_result = get_product_app_service().search_products(
                keyword=model_number, filters={"per_page": 1}
            )
            products = (
                products_result.get("data") or []
                if isinstance(products_result, dict)
                else products_result
            )
            if isinstance(products, list) and products:
                product = products[0]
                if isinstance(product, dict):
                    product_name = str(
                        product.get("name") or product.get("product_name") or model_number
                    )
                    specification = (
                        str(product.get("specification") or product.get("spec") or "") or None
                    )
                    unit = str(product.get("unit") or "个")
        except RECOVERABLE_ERRORS as lookup_err:
            logger.warning("print.workflow_label_dispatch: 产品查找失败: %s", lookup_err)
        return dict(
            get_print_application_service().print_single_label(
                product_name=product_name,
                model_number=model_number or None,
                specification=specification,
                unit=unit,
                quantity=quantity,
            )
            or {}
        )
    from app.services import get_printer_service

    svc = get_printer_service()
    if action == "view":
        return {"success": True, "redirect": "/console?view=print"}
    if action in ("list", "query"):
        return cast("dict[Any, Any]", svc.get_printers())
    if action == "print_label":
        return cast(
            "dict[Any, Any]",
            svc.print_label(
                str(params.get("file_path") or "").strip(),
                params.get("printer_name"),
                int(params.get("copies") or 1),
            ),
        )
    if action == "print_document":
        return cast(
            "dict[Any, Any]",
            svc.print_document(
                str(params.get("file_path") or "").strip(),
                params.get("printer_name"),
                bool(params.get("use_automation", False)),
            ),
        )
    if action == "test":
        return cast(
            "dict[Any, Any]", svc.test_printer(str(params.get("printer_name") or "").strip())
        )
    if action == "save_printer_selection":
        document_printer = params.get("document_printer")
        label_printer = params.get("label_printer")
        printers_result = dict(svc.get_printers() or {})
        printers = printers_result.get("printers", [])
        if not isinstance(printers, list):
            printers = []
        available_names = {
            (printer.get("name") or "").strip() for printer in printers if isinstance(printer, dict)
        }

        def is_valid(name: Any) -> bool:
            if name is None:
                return True
            value = str(name).strip()
            return value == "" or value in available_names

        if not is_valid(document_printer):
            return {"success": False, "message": "发货单打印机不在当前可用打印机列表中"}
        if not is_valid(label_printer):
            return {"success": False, "message": "标签打印机不在当前可用打印机列表中"}
        result = dict(
            svc.save_printer_selection(
                document_printer=(
                    str(document_printer).strip() if document_printer is not None else None
                ),
                label_printer=str(label_printer).strip() if label_printer is not None else None,
            )
            or {}
        )
        result.update(dict(svc.classify_printers(printers) or {}))
        return result
    return {"success": False, "message": f"未注册的 print 动作: {action}"}


def _registered_router_printer_list(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.services import get_system_service

    svc = get_system_service()
    if action == "view":
        return {"success": True, "redirect": "/console?view=printer-list"}
    if action in ("list", "query"):
        return svc.get_printer_config()
    if action == "set_default":
        return svc.set_default_printer(str(params.get("printer_name") or "").strip())
    return {"success": False, "message": f"未注册的 printer_list 动作: {action}"}


def _registered_router_settings(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.services import get_system_service

    svc = get_system_service()
    if action == "view":
        return {"success": True, "redirect": "/console?view=settings"}
    if action in ("query", "get_system_info"):
        return {"success": True, "data": svc.get_system_info()}
    if action == "get_startup_config":
        return {"success": True, "data": svc.get_startup_config()}
    if action == "enable_startup":
        return svc.enable_startup()
    if action == "disable_startup":
        return svc.disable_startup()
    return {"success": False, "message": f"未注册的 settings 动作: {action}"}


def _registered_router_employee(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.mod_sdk.employee_tool_registry import build_employee_tools_status

    if action in ("list", "query"):
        from app.application.capability_catalog import available_employees

        employees = available_employees(runtime_context)
        return {
            "success": True,
            "message": f"已发现 {len(employees)} 个员工",
            "data": [{**item, "employee_id": item["pack_id"]} for item in employees],
            "status": {"registered_tool_count": len(employees)},
        }
    if action not in {"execute", "context"}:
        return {"success": False, "message": f"未注册的 employee 动作: {action}"}
    employee_id = str(
        params.get("employee_id")
        or params.get("pack_id")
        or params.get("tool_name")
        or params.get("id")
        or ""
    ).strip()
    status = build_employee_tools_status()
    installed = status.get("employee_pack_tools") or []
    if not employee_id and user_message:
        for item in installed:
            if not isinstance(item, dict):
                continue
            candidate = str(item.get("pack_id") or item.get("tool_name") or "").strip()
            if candidate and candidate in user_message:
                employee_id = candidate
                break
    if not employee_id:
        return {
            "success": False,
            "message": "缺少 employee_id，请先用 employee.list 查看可用员工，或明确指定员工包 ID。",
            "data": {
                "available_employee_ids": [
                    str(x.get("pack_id") or "")
                    for x in installed
                    if isinstance(x, dict) and x.get("pack_id")
                ][:80]
            },
        }
    task = str(
        params.get("task")
        or params.get("user_request")
        or params.get("message")
        or user_message
        or ""
    ).strip()
    if not task:
        return {"success": False, "message": "缺少 task：请说明要让员工执行什么任务。"}
    input_data = params.get("input") if isinstance(params.get("input"), dict) else {}
    payload = dict(input_data or {})
    for key, value in params.items():
        if key in {"employee_id", "pack_id", "tool_name", "id", "task", "user_request", "input"}:
            continue
        payload.setdefault(key, value)
    for key in (
        "invoke_mode",
        "mode",
        "source",
        "client_surface",
        "root_employee_id",
        "upstream_outputs",
        "skip_collaboration",
    ):
        payload.pop(key, None)
    if "assignments" in payload and (
        action != "execute"
        or runtime_context.get("employee_collaboration_run") is True
        or runtime_context.get("_employee_assignment_plan") is True
    ):
        return {
            "success": False,
            "error_code": "employee_assignment_scope_denied",
            "message": "上下文协作与已有拆分节点不能再次派发执行任务",
        }
    if (
        action == "execute"
        and "assignments" not in payload
        and runtime_context.get("employee_collaboration_run") is not True
    ):
        from app.application.group_chat.employee_transport import submit_super_employee_assignment

        external = submit_super_employee_assignment(employee_id, task, payload, runtime_context)
        if external is not None:
            return external
    if action == "context" or runtime_context.get("employee_collaboration_run") is True:
        runtime_context = dict(runtime_context)
        runtime_context["employee_collaboration_run"] = True
        outputs = runtime_context.get("node_outputs")
        payload.update(
            invoke_mode="collaboration_context",
            source="employee_collaboration",
            client_surface="employee_runtime",
            root_employee_id=str(runtime_context.get("employee_id") or ""),
            upstream_outputs=dict(outputs) if isinstance(outputs, dict) else {},
            skip_collaboration=True,
        )
    payload.setdefault("source", "workflow_tool.employee")
    payload.setdefault("user_message", user_message)
    workspace_root = str(runtime_context.get("workspace_root") or "").strip() or None
    raw_user_id = params.get("user_id") or runtime_context.get("user_id") or 0
    try:
        numeric_user_id = int(raw_user_id)
    except (TypeError, ValueError):
        numeric_user_id = 0
    from app.application.employee_runtime.executor import execute_employee_task_local

    result = execute_employee_task_local(
        employee_id,
        task,
        payload,
        user_id=numeric_user_id,
        workspace_root=workspace_root,
        session_id=str(runtime_context.get("session_id") or params.get("session_id") or "") or None,
        runtime_context=runtime_context,
        context_only=action == "context",
    )
    ok = bool(result.get("success")) and (not bool(result.get("blocked_by_risk_gate")))
    from app.application.employee_runtime.result_verifier import pending_employee_result

    pending = pending_employee_result(result)
    artifacts = []
    if ok:
        from app.application.tools.workflow_spreadsheet_scope import employee_output_receipts

        artifacts = employee_output_receipts(employee_id, result, runtime_context, workspace_root)
    return {
        "success": ok,
        "message": (
            "员工任务已接收，尚待原任务完成"
            if pending
            else "员工执行完成"
            if ok
            else str(result.get("error") or "员工执行失败")
        ),
        "employee_id": employee_id,
        "data": result,
        "artifacts": artifacts,
        **pending,
    }
