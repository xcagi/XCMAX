"""AI 员工执行器（FHD 本地）：对齐 MODstore execute_employee_task 语义。"""

from __future__ import annotations

import importlib.util
import inspect
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from app.application.employee_runtime.agent_runner import _run_async, run_agent_handler
from app.application.employee_runtime.loader import (
    DIRECT_PYTHON_RUNTIME_MISSING_MSG,
    direct_python_pack_trust_error,
    pack_has_direct_python_runtime,
    verify_direct_python_pack_trust,
)
from app.application.shipment_excel_elt_security import (
    ShipmentEltPathError,
    open_elt_input_file,
    prepare_elt_output_path,
    resolve_elt_path,
)
from app.application.tool_execution_deadline import build_http_helpers
from app.mod_sdk.employee_specialized_tools import get_employee_tools, handle_specialized
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.path_io.path_utils import get_app_data_dir

logger = logging.getLogger(__name__)


def _build_enriched_ctx(employee_id: str, workspace_root: str) -> dict[str, Any]:
    """构建注入真实工具的 ctx（call_llm / http_get / http_post / specialized_tools）。

    补齐员工 run() 期望但原本缺失的 ctx 能力，让员工真正干活而非只靠 LLM 提示词。
    """
    ctx: dict[str, Any] = {
        "employee_id": employee_id,
        "workspace_root": workspace_root,
        "logger": logging.getLogger(f"employee.{employee_id}"),
        "specialized_tools": get_employee_tools(employee_id),
    }

    async def _call_llm(
        messages: list[dict[str, Any]], max_tokens: int = 4000, temperature: float = 0.7
    ) -> dict[str, Any]:
        try:
            from app.mod_sdk.mod_employee_llm import mod_employee_complete

            result = await mod_employee_complete(
                messages=messages, max_tokens=max_tokens, temperature=temperature
            )
            if isinstance(result, dict) and result.get("success"):
                return {"ok": True, "content": result.get("content", "")}
            return {
                "ok": False,
                "error": result.get("error", "LLM 调用失败")
                if isinstance(result, dict)
                else "未知错误",
            }
        except RECOVERABLE_ERRORS as exc:
            return {"ok": False, "error": repr(exc)}

    ctx["call_llm"] = _call_llm
    ctx["http_get"], ctx["http_post"] = build_http_helpers()
    return ctx


def _get_section(config: dict[str, Any], key: str) -> dict[str, Any]:
    val = config.get(key) if isinstance(config, dict) else None
    return val if isinstance(val, dict) else {}


def _normalize_actions_cfg(config: dict[str, Any]) -> dict[str, Any]:
    actions_cfg = _get_section(config, "actions")
    inner = (
        actions_cfg.get("actions") if isinstance(actions_cfg.get("actions"), dict) else actions_cfg
    )
    return inner if isinstance(inner, dict) else actions_cfg


def _handler_list(actions_cfg: dict[str, Any]) -> list[str]:
    raw = actions_cfg.get("handlers") or ["echo"]
    return [str(x).strip() for x in raw if str(x).strip()]


def _perception_real(config: dict[str, Any], input_data: dict[str, Any]) -> dict[str, Any]:
    p_cfg = _get_section(config, "perception")
    p_type = str(p_cfg.get("type") or "text").strip().lower()
    payload = input_data or {}
    return {"normalized_input": payload, "type": p_type}


def _memory_light(ctx: dict[str, Any]) -> dict[str, Any]:
    return {"session": {"employee_id": ctx.get("employee_id")}, "long_term": None}


def _resolve_file_path(args: dict[str, Any], workspace_root: str | None) -> Path | None:
    raw = str(args.get("file_path") or args.get("path") or "").strip()
    if not raw:
        return None
    try:
        candidate = resolve_elt_path(raw, workspace_root=workspace_root)
        with open_elt_input_file(candidate, workspace_root=workspace_root):
            pass
    except (OSError, ShipmentEltPathError):
        return None
    return candidate


def _import_module_from_path(module_path: Path, module_label: str):
    spec = importlib.util.spec_from_file_location(module_label, str(module_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_maybe_async(fn, *args, **kwargs):
    out = fn(*args, **kwargs)
    if inspect.isawaitable(out):
        return _run_async(out)
    return out


def _find_vendor_convert_module(pack_root: Path) -> Path | None:
    backend = pack_root / "backend"
    if not backend.is_dir():
        return None
    for py in backend.rglob("convert.py"):
        if "vendor" in py.as_posix().lower():
            return py
    return None


def _load_rule_spec(pack_root: Path) -> dict[str, Any]:
    spec_path = pack_root / "rule_spec.json"
    if not spec_path.is_file():
        return {}
    try:
        data = json.loads(spec_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except RECOVERABLE_ERRORS:
        return {}


def _action_vendor_convert(
    pack_root: Path,
    employee_id: str,
    payload: dict[str, Any],
    workspace_root: str | None,
) -> dict[str, Any]:
    convert_py = _find_vendor_convert_module(pack_root)
    if convert_py is None:
        return {"handler": "direct_python", "ok": False, "error": DIRECT_PYTHON_RUNTIME_MISSING_MSG}
    mod = _import_module_from_path(
        convert_py, f"_xcagi_emp_convert_{employee_id.replace('-', '_')}"
    )
    if mod is None or not callable(getattr(mod, "convert_file", None)):
        return {"handler": "direct_python", "ok": False, "error": "vendor convert 模块无效"}
    is_generate = "generate" in employee_id.lower()
    rule_spec = _load_rule_spec(pack_root)
    default_out = str(rule_spec.get("default_output_relpath") or "outputs/data.json")
    output_name = Path(default_out).name
    # A packaged macOS app (and especially a mounted DMG) is read-only.  Input
    # placeholders and generated documents therefore belong to a path that has
    # passed the shared ETL workspace sandbox, never to ``mods/_employees``.
    # Request data can nominate a workspace only when it is already under a
    # trusted root; ``resolve_elt_output_path`` rejects traversal and rebuilds
    # the final path under that root.
    requested_root = str(workspace_root or get_app_data_dir()).strip()
    try:
        output_path = prepare_elt_output_path(
            str(Path(requested_root) / "outputs" / output_name),
            workspace_root=workspace_root,
        )
    except ShipmentEltPathError:
        return {"handler": "direct_python", "ok": False, "error": "工作区不在允许范围"}
    workspace = output_path.parent.parent
    src = _resolve_file_path(payload, str(workspace))
    if not is_generate and src is None:
        return {"handler": "direct_python", "ok": False, "error": "缺少有效 file_path"}
    vendor_payload = {
        k: v for k, v in payload.items() if k not in ("file_path", "path", "output_path")
    }
    if payload.get("user_request") and not any(
        vendor_payload.get(key) for key in ("user_query", "plain_text", "task")
    ):
        vendor_payload["user_query"] = payload["user_request"]
    if is_generate:
        src = src or (
            workspace / ".xcagi" / "employee-inputs" / f"{employee_id}-{uuid.uuid4().hex}.json"
        )
        if not src.is_file() and payload.get("user_request"):
            payload_path = src
            payload_path.parent.mkdir(parents=True, exist_ok=True)
            # The request remains in memory via ``vendor_payload``.  Persist only a
            # non-sensitive placeholder because converters require a source path.
            payload_path.write_text("{}", encoding="utf-8")
            src = payload_path
        if not src or not src.is_file():
            return {
                "handler": "direct_python",
                "ok": False,
                "error": "生成类员工需要 JSON 输入或 user_request",
            }
    ctx = {"employee_id": employee_id, "workspace_root": str(workspace)}
    convert_fn = mod.convert_file
    try:
        result = _run_maybe_async(
            convert_fn,
            src,
            output_path,
            template_path=None,
            payload=vendor_payload,
            ctx=ctx,
            rule_spec=rule_spec,
        )
    except RECOVERABLE_ERRORS:
        logger.exception("vendor convert failed")
        return {"handler": "direct_python", "ok": False, "error": "转换失败，请查看服务日志"}
    return {
        "handler": "direct_python",
        "ok": True,
        "output": result if isinstance(result, dict) else {"result": result},
        "output_path": str(output_path),
    }


def _action_direct_python_module(
    pack_root: Path,
    employee_id: str,
    actions_cfg: dict[str, Any],
    reasoning: dict[str, Any],
    task: str,
    workspace_root: str | None,
) -> dict[str, Any]:
    direct_cfg = (
        actions_cfg.get("direct_python")
        if isinstance(actions_cfg.get("direct_python"), dict)
        else {}
    )
    if not isinstance(direct_cfg, dict):
        direct_cfg = {}
    module_name = str(direct_cfg.get("module") or "worker").strip() or "worker"
    payload = dict((reasoning or {}).get("input") or {})
    for key in ("file_path", "workspace_root", "user_request", "output_path"):
        if key in (reasoning or {}) and key not in payload:
            payload[key] = reasoning[key]
    payload.setdefault("task", task)
    payload.setdefault("workspace_root", str(workspace_root or os.getcwd()))
    module_path = pack_root / "backend" / "employees" / f"{module_name}.py"
    if not module_path.is_file():
        for py in (pack_root / "backend" / "employees").glob("*.py"):
            if not py.name.startswith("_"):
                module_path = py
                break
    if not module_path.is_file():
        if _find_vendor_convert_module(pack_root):
            return _action_vendor_convert(pack_root, employee_id, payload, workspace_root)
        return {"handler": "direct_python", "ok": False, "error": DIRECT_PYTHON_RUNTIME_MISSING_MSG}
    mod = _import_module_from_path(
        module_path,
        f"_xcagi_emp_{employee_id.replace('-', '_')}_{module_path.stem}",
    )
    if mod is None:
        return {"handler": "direct_python", "ok": False, "error": f"无法加载 {module_path}"}
    run_fn = getattr(mod, "run", None)
    if not callable(run_fn):
        return {"handler": "direct_python", "ok": False, "error": "module has no run(payload, ctx)"}
    # No-file document requests use deterministic vendor conversion.
    is_generate = "generate" in employee_id.lower()
    has_file = bool(str(payload.get("file_path") or payload.get("path") or "").strip())
    if is_generate and not has_file and str(payload.get("user_request") or "").strip():
        return _action_vendor_convert(pack_root, employee_id, payload, workspace_root)
    ctx = _build_enriched_ctx(employee_id, payload["workspace_root"])
    # 拦截 specialized handler：直接走专属工具调度，不调用员工 run()
    if str(payload.get("handler") or "").strip() == "specialized":
        spec_out = _run_maybe_async(handle_specialized, employee_id, payload, ctx)
        if isinstance(spec_out, dict):
            return {
                "handler": "specialized",
                "ok": bool(spec_out.get("ok", True)),
                "output": spec_out,
            }
    out = _run_maybe_async(run_fn, payload, ctx)
    if isinstance(out, dict):
        return {
            "handler": "direct_python",
            "ok": bool(out.get("ok", out.get("success", True))),
            "output": out,
        }
    return {"handler": "direct_python", "ok": True, "output": out}


def _cognition_fhd(
    config: dict[str, Any],
    perceived: dict[str, Any],
    memory: dict[str, Any],
    task: str,
    *,
    defer_to_runtime: bool = False,
) -> dict[str, Any]:
    cog_cfg = _get_section(config, "cognition")
    agent = cog_cfg.get("agent") if isinstance(cog_cfg.get("agent"), dict) else {}
    if not isinstance(agent, dict):
        agent = {}
    system_prompt = str(
        agent.get("system_prompt") or cog_cfg.get("system_prompt") or "你是智能员工助手。"
    )
    normalized = perceived.get("normalized_input") if isinstance(perceived, dict) else {}
    if defer_to_runtime:
        return {
            "reasoning": "",
            "input": normalized if isinstance(normalized, dict) else {},
            "memory": memory,
            "system_prompt": system_prompt,
            "skipped_cognition": True,
        }
    model_cfg = agent.get("model") if isinstance(agent.get("model"), dict) else {}
    if not isinstance(model_cfg, dict):
        model_cfg = {}
    max_tokens = int(model_cfg.get("max_tokens") or 4000)
    user_payload = json.dumps({"task": task, "input": normalized}, ensure_ascii=False)[:12000]
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_payload},
    ]
    try:
        from app.application.employee_runtime.agent_runner import _chat_completion, _run_async

        raw = _run_async(_chat_completion(messages, max_tokens=max_tokens))
    except RECOVERABLE_ERRORS:
        logger.exception("employee cognition failed")
        return {"reasoning": "", "error": "员工推理暂不可用", "input": normalized, "memory": memory}
    if raw.get("error"):
        return {
            "reasoning": "",
            "error": "员工推理暂不可用",
            "error_code": raw.get("error_code"),
            "retryable": raw.get("retryable"),
            "input": normalized,
            "memory": memory,
        }
    choices = raw.get("choices") or []
    text = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "")
    return {
        "reasoning": text,
        "input": normalized if isinstance(normalized, dict) else {},
        "memory": memory,
        "llm_raw": raw,
        "system_prompt": system_prompt,
    }


def _actions_fhd(
    config: dict[str, Any],
    reasoning: dict[str, Any],
    task: str,
    employee_id: str,
    pack_root: Path,
    workspace_root: str | None,
    *,
    agent_tools: list[dict[str, Any]] | None = None,
    agent_gate: Any = None,
    runtime_context: dict[str, Any] | None = None,
    on_event: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    actions_cfg = _normalize_actions_cfg(config)
    handlers = _handler_list(actions_cfg)
    # A development operation already has an active tool call. Rebind it below
    # before running its specialized primitive, even when its pack also has an agent.
    raw_input = reasoning.get("input") if isinstance(reasoning, dict) else None
    if (
        ("agent" not in handlers or "_development_contract" in (runtime_context or {}))
        and isinstance(raw_input, dict)
        and str(raw_input.get("handler") or "").strip() == "specialized"
    ):
        ws = str(workspace_root or os.getcwd())
        spec_ctx = _build_enriched_ctx(employee_id, ws)
        from app.application.agent_orchestrator.verification_development import (
            specialized_development_context,
        )

        try:
            bound = specialized_development_context(
                employee_id, raw_input, dict(runtime_context or {})
            )
            spec_ctx.update(bound)
            spec_ctx["employee_id"] = employee_id
            spec_out = _run_maybe_async(handle_specialized, employee_id, raw_input, spec_ctx)
        except PermissionError as exc:
            spec_out = {
                "ok": False,
                "error": str(exc),
                "retryable": False,
                "execution": {"outcome": "not_executed", "committed": False},
            }
        return {
            "task": task,
            "handlers": ["specialized"],
            "outputs": [
                {
                    "handler": "specialized",
                    "ok": bool(spec_out.get("ok", True)) if isinstance(spec_out, dict) else True,
                    "output": spec_out,
                }
            ],
            "summary": "executed specialized handler",
        }
    outputs: list[dict[str, Any]] = []
    for handler in handlers:
        if handler == "echo":
            outputs.append({"handler": "echo", "output": reasoning.get("reasoning", "")})
        elif handler == "direct_python":
            if not pack_has_direct_python_runtime(pack_root):
                outputs.append(
                    {
                        "handler": "direct_python",
                        "ok": False,
                        "error": DIRECT_PYTHON_RUNTIME_MISSING_MSG,
                    }
                )
            else:
                trust_error = direct_python_pack_trust_error(
                    pack_root, verifier=verify_direct_python_pack_trust
                )
                outputs.append(
                    trust_error
                    or _action_direct_python_module(
                        pack_root, employee_id, actions_cfg, reasoning, task, workspace_root
                    )
                )
        elif handler == "agent":
            outputs.append(
                run_agent_handler(
                    actions_cfg,
                    reasoning,
                    task,
                    employee_id,
                    workspace_root=workspace_root,
                    tools=agent_tools,
                    gate=agent_gate,
                    runtime_context=runtime_context,
                    on_event=on_event,
                    settings=settings,
                )
            )
        elif handler == "llm_md":
            outputs.append({"handler": "llm_md", "output": reasoning.get("reasoning", "")})
        else:
            outputs.append(
                {
                    "handler": handler,
                    "ok": False,
                    "retryable": False,
                    "error": "unsupported handler in FHD local executor",
                }
            )
    return {
        "task": task,
        "handlers": handlers,
        "outputs": outputs,
        "summary": f"executed {len(outputs)} handlers",
    }


def _handlers_execution_ok(result: dict[str, Any]) -> bool:
    from app.application.employee_runtime.result_verifier import execution_result_error

    return not execution_result_error(result)


def execute_employee_task_local(
    employee_id: str,
    task: str,
    input_data: dict[str, Any] | None = None,
    user_id: int = 0,
    *,
    workspace_root: str | None = None,
    session_id: str | None = None,
    runtime_context: dict[str, Any] | None = None,
    context_only: bool = False,
) -> dict[str, Any]:
    """委托给 EmployeeAgent 执行本地 employee_pack，保持原返回契约。"""
    from contextlib import nullcontext

    from app.application.employee_runtime.agent import EmployeeAgent
    from app.application.employee_runtime.loader import candidate_pack_ids
    from app.application.employee_runtime.tool_scope import host_employee_denial
    from app.application.office_parse_app_service import EMPLOYEE_BY_SUFFIX
    from app.application.tools.workflow_spreadsheet_scope import (
        office_reader_input,
        publish_reader_output,
        publish_workbook_output,
        workbook_writer_input,
    )
    from app.domain.workbook_write_contract import WORKBOOK_READER, WORKBOOK_WRITER
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

    context = dict(runtime_context or {})
    from app.application.agent_orchestrator.verification_development import (
        development_action,
        publish_development_result,
        specialized_development_context,
    )

    development = bool(
        not context_only
        and development_action({"employee_id": employee_id, "input": input_data or {}})[1]
        and any(
            key in context for key in ("_actor_authorization", "_development_contract", "run_id")
        )
    )
    if development:
        try:
            context = specialized_development_context(employee_id, input_data or {}, context)
            workspace_root = context["workspace_root"]
        except (OSError, ValueError, TypeError) as exc:
            return {
                "success": False,
                "error_code": "development_execution_denied",
                "error": str(exc),
                "retryable": False,
                "execution": {"outcome": "not_executed", "committed": False},
            }
    candidates = candidate_pack_ids(employee_id) if "_actor_authorization" in context else []
    if denial := host_employee_denial(candidates, input_data or {}, context):
        return denial
    reader = next((pack for pack in candidates if pack in EMPLOYEE_BY_SUFFIX.values()), None)
    writer = WORKBOOK_WRITER in candidates and "_actor_authorization" in context
    if (
        (reader or writer)
        and context_only
        and not any(
            key in (input_data or {})
            for key in (
                "upload_id",
                "file_path",
                "path",
                "excel_path",
                "template_path",
                "template_relpath",
                "output_path",
                "output_relpath",
                "workspace_root",
            )
        )
    ):
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial

        if denial := actor_tool_denial("employee", "context", context):
            return {"success": False, **denial}
        if writer:
            # Introspection must not be answered with a write denial: the caller
            # asked which inputs the writer requires, so return that contract.
            from app.domain.workbook_write_contract import WORKBOOK_WRITE_INPUT

            return {
                "success": True,
                "employee_id": employee_id,
                "context": "workbook_write",
                "input_schema": WORKBOOK_WRITE_INPUT,
            }
        reader = None
    scoped_workbook = (
        context.get("source") == "xiaox_runtime"
        and employee_id in (WORKBOOK_READER, WORKBOOK_WRITER)
        and not context_only
    )
    scope = (
        office_reader_input(reader, input_data or {}, context, ephemeral=scoped_workbook)
        if reader
        else workbook_writer_input(input_data or {}, context)
        if writer
        else nullcontext(input_data)
    )
    try:
        with scope as payload:
            output_name = payload.pop("output_name", None) if writer and payload else None
            result = EmployeeAgent(employee_id).run(
                task,
                payload,
                user_id=user_id,
                workspace_root=payload["workspace_root"]
                if (reader or writer) and payload
                else workspace_root,
                session_id=session_id,
                runtime_context=context,
                scoped_workbook=scoped_workbook,
            )
            if development:
                return publish_development_result(result, context)
            if (writer or scoped_workbook) and payload and result.get("success") is True:
                return publish_workbook_output(
                    reader or WORKBOOK_WRITER,
                    result,
                    context,
                    payload["workspace_root"],
                    output_name=output_name,
                )
            if reader and payload and result.get("success") is True:
                return publish_reader_output(reader, result, context, payload["workspace_root"])
            return result
    except (PermissionError, AgentModAuthorizationError) as exc:
        return {"success": False, "error_code": "employee_file_access_denied", "error": str(exc)}


__all__ = ["execute_employee_task_local"]
