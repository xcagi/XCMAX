"""MCP schemas and safe validation feedback from the existing tool catalog."""

from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.infrastructure.xiaox.tool_names import DIRECT_ACTION_TOOLS, XIAOX_TOOL_NAMES

if TYPE_CHECKING:
    from jsonschema import ValidationError
    from mcp.types import Tool


def schema_violation(error: ValidationError) -> dict[str, str | int | float | list[str]]:
    """Show the matching variant's bad field without exposing its instance or message."""
    while error.validator == "oneOf" and error.context and isinstance(error.instance, dict):
        matching = []
        for index, branch in enumerate(error.validator_value):
            if not isinstance(branch, dict):
                continue
            checks = {
                name: field["const"]
                for name, field in (branch.get("properties") or {}).items()
                if isinstance(field, dict) and "const" in field
            }
            if checks and all(
                name in error.instance and error.instance[name] == value
                for name, value in checks.items()
            ):
                matching.append(index)
        if len(matching) != 1:
            break
        child = next(
            (
                item
                for item in error.context
                if item.schema_path and item.schema_path[0] == matching[0]
            ),
            None,
        )
        if child is None:
            break
        error = child
    schema_path = list(error.absolute_schema_path)
    fields = {
        name
        for keyword, name in zip(schema_path, schema_path[1:], strict=False)
        if keyword == "properties"
    }
    path = "$" + "".join(
        f"[{part}]"
        if isinstance(part, int)
        else f".{part}"
        if part in fields and part.isidentifier()
        else ".*"
        for part in list(error.absolute_path)[:12]
    )
    violation: dict[str, str | int | float | list[str]] = {
        "path": path[:180],
        "validator": str(error.validator or "schema")[:32],
    }
    if error.validator == "type":
        from jsonschema import Draft202012Validator

        expected = error.validator_value
        violation["expected"] = expected if isinstance(expected, list) else str(expected)
        violation["received"] = next(
            (
                name
                for name in ("null", "boolean", "string", "array", "object", "integer", "number")
                if Draft202012Validator.TYPE_CHECKER.is_type(error.instance, name)
            ),
            "unknown",
        )
    if (error.validator == "pattern" and len(error.validator_value) <= 256) or error.validator in {
        "maximum",
        "minimum",
        "maxLength",
        "minLength",
        "maxItems",
        "minItems",
    }:
        violation["expected"] = error.validator_value
    if error.validator == "additionalProperties" and not error.schema.get("patternProperties"):
        properties = error.schema.get("properties", {})
        if isinstance(properties, dict) and len(properties) <= 24:
            violation["allowed"] = list(properties)
    if error.validator == "required" and isinstance(error.instance, dict):
        missing = [
            name
            for name in error.validator_value
            if name not in error.instance and len(name) <= 48 and name.isidentifier()
        ][:4]
        if missing:
            violation["missing"] = missing
    return violation


def action_schema_violation(
    spec: ToolActionSpecV2, params: dict[str, Any]
) -> dict[str, str | int | float | list[str]]:
    from jsonschema import Draft202012Validator, SchemaError
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    try:
        validator = Draft202012Validator(spec.input_schema, registry=Registry())
        error = next(validator.iter_errors(params), None)
    except (SchemaError, Unresolvable):
        return {"path": "$", "validator": "schema"}
    return schema_violation(error) if error is not None else {}


def mcp_tool_definitions(
    visible_actions: Iterable[tuple[str, str]] | None = None,
) -> list[Tool]:
    """Use MCP SDK types; schema is glue around the existing capability catalog."""
    from mcp.types import Tool

    fields: dict[str, dict[str, str | list[str]]] = {
        "tool_id": {"type": "string"},
        "action": {"type": "string"},
    }
    visible = list(visible_actions) if visible_actions is not None else None
    if visible:
        # Keep the schema linear in catalog size. The bridge enforces valid pairs
        # and current permission on every call.
        fields = {
            "tool_id": {"type": "string", "enum": sorted({tool_id for tool_id, _ in visible})},
            "action": {"type": "string", "enum": sorted({action for _, action in visible})},
        }
    definitions = [
        (
            "capability_search",
            "检索当前账号获授权的企业工具，以及本轮桌面提供的可见页面和手动操作入口。query 留空可分页浏览。",
            {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30},
                "offset": {"type": "integer", "minimum": 0},
            },
            [],
        ),
        (
            "capability_describe",
            "读取当前能力的精确参数和结果契约、风险及 schema_digest；执行动作必须使用此摘要。",
            fields,
            ["tool_id", "action"],
        ),
        (
            "execute_action",
            "提交企业动作到受控任务链。待审批或未知结果不是完成，不可更换调用标识重复提交。",
            {
                **fields,
                "call_id": {"type": "string"},
                "goal_node_id": {"type": "string", "minLength": 1, "maxLength": 80},
                "schema_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                "params": {"type": "object"},
            },
            ["tool_id", "action", "call_id", "schema_digest", "params"],
        ),
        (
            "task_evidence",
            "读取本次运行已提交动作的真实任务状态和证据。",
            {"call_id": {"type": "string"}},
            ["call_id"],
        ),
        (
            "request_input",
            "仅当缺失信息确实阻断当前交付或业务操作缺关键参数时登记问题并等待；"
            "可在对话内完成的草案和修订应先直接交付，不得为对话内修订索要任务或目标内部 ID。"
            "提问不等于任务完成，也不构成审批或执行授权。",
            {"question": {"type": "string"}},
            ["question"],
        ),
        (
            "task_recovery_context",
            "读取原子任务的局部失败、影响范围、已核验成果、剩余目标和严格计划修订合同。",
            {"call_id": {"type": "string", "minLength": 1, "maxLength": 160}},
            ["call_id"],
        ),
        (
            "propose_task_strategies",
            "在原任务登记并预审多个替代策略，不执行业务。先读取 task_recovery_context 的"
            "strategies.batch_schema 和 context_digest；保留失败候选与证据后由原线程比较。",
            {
                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "batch": {"type": "object"},
            },
            ["call_id", "batch"],
        ),
        (
            "evaluate_task_plans",
            "独立评估原 propose_task_strategies 已登记候选的同一 ID、修订和 schema。"
            "登记后重新读取 task_recovery_context.selection 中的 context_digest；"
            "模型不得指定宿主权重或赢家。只读预演不执行业务动作，返回 selection_id 不代表已执行。",
            {
                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "candidate_set": {"type": "object"},
            },
            ["call_id", "candidate_set"],
        ),
        (
            "revise_task_plan",
            "在原任务上提交局部替代子图。必须先读取 task_recovery_context 和当前能力契约；"
            "未知副作用须先对账，权限、审批、预算和目标保持原约束。提交成功不代表业务完成。",
            {
                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "attempt_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "selection_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                "strategy_candidate_id": {"type": "string", "minLength": 1, "maxLength": 80},
                "selection_reason": {"type": "string", "minLength": 1, "maxLength": 4000},
                "revision": {"type": "object"},
                "schema_digests": {
                    "type": "object",
                    "additionalProperties": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                },
            },
            ["call_id", "attempt_id"],
        ),
    ]
    definitions_by_name = {
        name: (description, props, required) for name, description, props, required in definitions
    }
    tools = [
        Tool(
            name=name,
            description=description,
            input_schema={
                "type": "object",
                "properties": props,
                "required": required,
                "additionalProperties": False,
            },
        )
        for name in XIAOX_TOOL_NAMES
        if name
        not in {
            "assess_task",
            "execute_employee",
            "task_plan_read",
            "task_plan_revise",
            *DIRECT_ACTION_TOOLS,
        }
        if visible != [] or name not in {"capability_describe", "execute_action"}
        for description, props, required in [definitions_by_name[name]]
    ]
    from app.application.agent_runtime.task_complexity import complexity_tool_schema
    from app.domain.task_lifecycle.hierarchy import HierarchyRevision

    tools.insert(
        0,
        Tool(
            name="assess_task",
            description=(
                "用当前SDK推理提交原任务十二维复杂度及策略评估，不执行业务、不扩张目标或权限。"
                "无参读取当前观察版本和授权能力；提交须匹配版本与摘要。纯回复无需额外识别调用。"
            ),
            input_schema=complexity_tool_schema(),
        ),
    )
    tools.extend(
        [
            Tool(
                name="task_plan_read",
                description=(
                    "读取原 SQL 任务的层级目标、计划版本、可执行叶节点、剩余资源和原回执。"
                    "简单任务无需建树；规划成功不等于业务完成。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "node_id": {"type": "string", "minLength": 1, "maxLength": 80},
                        "offset": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 32},
                    },
                    "additionalProperties": False,
                },
            ),
            Tool(
                name="task_plan_revise",
                description=(
                    "提交模型自主选择的局部层级分解；expected_version 来自 task_plan_read。"
                    "替换指定父目标的直接子节点，保留其他分支及已执行节点；"
                    "需求 source 必须引用原始目标原文。按需递归，无最少三个任务限制。"
                    "保留原失败节点；原回执证明没有业务效果时，可用 replacements 显式关联新替代节点。"
                    "只提交计划，实际动作仍使用 execute_action/execute_employee 和 goal_node_id。"
                ),
                input_schema=HierarchyRevision.model_json_schema(),
            ),
        ]
    )
    if visible is None or ("employee", "execute") in visible:
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

        employee = get_tool_action_spec("employee", "execute")
        if employee is not None:
            action = next(tool for tool in tools if tool.name == "execute_action")
            action.input_schema["allOf"] = [
                {
                    "if": {
                        "required": ["tool_id", "action"],
                        "properties": {
                            "tool_id": {"const": "employee"},
                            "action": {"const": "execute"},
                        },
                    },
                    "then": {"properties": {"params": employee.input_schema}},
                }
            ]
            direct_schema = copy.deepcopy(employee.input_schema)
            direct_schema["properties"].update(
                {
                    "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                    "goal_node_id": {"type": "string", "minLength": 1, "maxLength": 80},
                    "schema_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                }
            )
            direct_schema["required"] = [
                *direct_schema.get("required", []),
                "call_id",
                "schema_digest",
            ]
            tools.append(
                Tool(
                    name="execute_employee",
                    description=(
                        "直接执行已授权 AI 员工。参数使用 employee.execute 的原生对象契约；"
                        "先从 capability_describe 读取 schema_digest。写入仍走原审批与独立质检。"
                    ),
                    input_schema=direct_schema,
                )
            )
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    for name, (tool_id, action_name) in DIRECT_ACTION_TOOLS.items():
        if visible is not None and (tool_id, action_name) not in visible:
            continue
        spec = get_tool_action_spec(tool_id, action_name)
        if spec is None:
            continue
        generic = next(tool for tool in tools if tool.name == "execute_action")
        generic.input_schema.setdefault("allOf", []).append(
            {
                "if": {
                    "required": ["tool_id", "action"],
                    "properties": {"tool_id": {"const": tool_id}, "action": {"const": action_name}},
                },
                "then": {"properties": {"params": spec.input_schema}},
            }
        )
        direct_schema = copy.deepcopy(spec.input_schema)
        direct_schema["properties"].update(
            {
                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "goal_node_id": {"type": "string", "minLength": 1, "maxLength": 80},
                "schema_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
            }
        )
        direct_schema["required"] = [
            *direct_schema.get("required", []),
            "call_id",
            "schema_digest",
        ]
        tools.append(
            Tool(
                name=name,
                description=f"执行已授权的 {tool_id}.{action_name}；参数直接使用原能力契约，先读取 schema_digest。",
                input_schema=direct_schema,
            )
        )
    return tools
