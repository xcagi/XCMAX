from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

# Preserve the existing schema adapter entry points for callers.
from app.application.agent_orchestrator.tool_schema import (
    _deferred_input_error as _deferred_input_error,
)
from app.application.agent_orchestrator.tool_schema import (
    _is_empty as _is_empty,
)
from app.application.agent_orchestrator.tool_schema import (
    _nonempty_required as _nonempty_required,
)
from app.application.agent_orchestrator.tool_schema import (
    _numeric_bound_error as _numeric_bound_error,
)
from app.application.agent_orchestrator.tool_schema import (
    _reference_paths as _reference_paths,
)
from app.application.agent_orchestrator.tool_schema import (
    _string_constraint_error as _string_constraint_error,
)
from app.application.agent_orchestrator.tool_schema import (
    _supported_format as _supported_format,
)
from app.application.agent_orchestrator.tool_schema import (
    _type_matches as _type_matches,
)
from app.application.agent_orchestrator.tool_schema import (
    _validate_input_payload as _validate_input_payload,
)
from app.application.agent_orchestrator.tool_schema import (
    _validate_schema_payload as _validate_schema_payload,
)
from app.application.agent_orchestrator.tool_schema import (
    validate_schema_object as validate_schema_object,
)

# Re-export tool data for existing callers.
from app.application.agent_orchestrator.tool_spec_data import (  # noqa: F401
    _BUSINESS_ENTITIES,
    _DEFAULT_OUTPUT_SCHEMA,
    _SPECIAL_INPUT_SCHEMAS,
    _SPECIAL_OUTPUT_SCHEMAS,
    _SPECIAL_TOOL_CONTRACTS,
)
from app.application.agent_orchestrator.tool_spec_data.constants import (
    AIOPEN_DEFAULT_RISK,
    AIOPEN_LOW_RISK,
    AIOPEN_LOW_RISK_ACTIONS,
    DATASET_RAG_READ_ACTIONS,
    DATASET_RAG_READ_PERMISSION,
    DATASET_RAG_WRITE_PERMISSION,
    DEFAULT_COST,
    DEFAULT_LOW_RISK_COST,
    DEFAULT_RETRY,
    DEFAULT_TIMEOUT_SECONDS,
    PERMISSION_BARE_PREFIX_TOOLS,
    PERMISSION_OVERRIDES,
    TOOL_ACTION_COST_OVERRIDES,
)
from app.application.agent_orchestrator.tool_spec_data.contract_samples import _default_fixture
from app.utils.operational_errors import RECOVERABLE_ERRORS

RiskLevel = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class ToolActionSpecV2:
    tool_id: str
    action: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=lambda: dict(_DEFAULT_OUTPUT_SCHEMA))
    risk: RiskLevel = "medium"
    permission: str = ""
    cost_units: int = 0
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    retry: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_RETRY))
    idempotent: bool = False
    required_params: list[str] = field(default_factory=list)
    availability: str = "shared"
    contract_samples: list[dict[str, Any]] = field(default_factory=list)
    version: str = "2"
    read_only: bool = False
    read_only_if_unset: list[str] = field(default_factory=list)
    owner_mod_id: str = ""
    policy: dict[str, Any] = field(default_factory=dict)

    @property
    def schema_digest(self) -> str:
        """Bind discovery and dispatch to the same host-owned action contract."""
        contract = {
            key: value
            for key, value in self.to_dict().items()
            if key not in {"description", "contract_samples", "test_fixtures"}
        }
        return hashlib.sha256(
            json.dumps(
                contract, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()

    def is_read_only_call(self, params: dict[str, Any]) -> bool:
        """Resolve host-declared effects from the validated call, before dispatch."""
        if self.read_only:
            return True
        if (self.tool_id, self.action) == ("employee", "execute") and _validate_schema_payload(
            self.input_schema, params, subject="工具参数"
        )[0]:
            from app.application.agent_orchestrator.verification_development import (
                trusted_development_reader,
            )
            from app.application.agent_orchestrator.verification_workbook import (
                trusted_workbook_reader,
            )

            if trusted_workbook_reader(params) or trusted_development_reader(params):
                return True
        return (
            bool(self.read_only_if_unset)
            and validate_schema_object(self.input_schema, params)[0]
            and all(
                params.get(key) is None or params.get(key) == "" for key in self.read_only_if_unset
            )
        )

    @property
    def approval_required(self) -> bool:
        return not (self.read_only and self.risk == "low")

    @property
    def receipt_permission(self) -> str:
        """Keep action-level audit identity without changing the real RBAC gate."""
        if (
            self.tool_id == "document_template"
            or (self.tool_id == "materials" and self.permission == "material.edit")
            or (
                self.tool_id in {"shipment_records", "shipment_orders"}
                and self.permission == "shipment.edit"
                and self.action != "clear"
            )
        ):
            return f"tool.{self.tool_id}.{self.action}"
        return self.permission

    @property
    def test_fixtures(self) -> list[dict[str, Any]]:
        """Compat alias for contract_samples (historical name)."""
        return self.contract_samples

    def to_dict(self) -> dict[str, Any]:
        return {
            **deepcopy(self.policy),
            "tool_id": self.tool_id,
            "action": self.action,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "risk": self.risk,
            "permission": self.permission,
            "cost_units": self.cost_units,
            "timeout_seconds": self.timeout_seconds,
            "retry": self.retry,
            "idempotent": self.idempotent,
            "version": self.version,
            "read_only": self.read_only,
            "read_only_if_unset": list(self.read_only_if_unset),
            "owner_mod_id": self.owner_mod_id,
            "required_params": self.required_params,
            "availability": self.availability,
            "contract_samples": self.contract_samples,
            "test_fixtures": self.contract_samples,  # compat alias
        }


@dataclass(frozen=True)
class ToolValidationResult:
    ok: bool
    tool_id: str
    action: str
    spec: ToolActionSpecV2 | None = None
    error_code: str = ""
    message: str = ""
    normalized_params: dict[str, Any] | None = None


def _normalize_tool_action(action: str, params: dict[str, Any] | None = None) -> str:
    from app.services.tools_execution.registry import _normalize_action

    return _normalize_action(action, params)


def _risk_value(value: Any) -> RiskLevel:
    text = str(value or "medium").strip().lower()
    if text in {"low", "medium", "high"}:
        return cast(RiskLevel, text)
    return "medium"


def _schema_from_required(required_params: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "required": list(required_params),
        "properties": {key: {"not": {"type": "null"}} for key in required_params},
    }


def _special_permission(tool_id: str, action: str) -> str:
    if tool_id == "products" and action in {"exists", "query"}:
        return "product.view"
    if tool_id == "shipment_records" and action in {"query", "list"}:
        return "shipment.view"
    if tool_id == "shipment_orders" and action in {"generate", "generate_batch"}:
        return "shipment.create"
    if tool_id == "materials" and action in {"list", "query"}:
        return "material.view"
    if tool_id == "materials" and action in {"create", "update", "delete", "batch_delete", "clear"}:
        return "material.edit"
    if (tool_id, action) == ("customers", "query"):
        return "customer.view"
    if tool_id == "customers" and action in {
        "ensure_exists",
        "delete",
        "batch_delete",
        "clear",
    }:
        return "customer.edit"
    if tool_id == "products" and action == "clear":
        return "product.edit"
    if tool_id == "shipment_records" and action == "clear":
        return "shipment.edit"
    if tool_id in PERMISSION_BARE_PREFIX_TOOLS:
        if (tool_id, action) == ("employee", "context"):
            return "employee.execute"
        return f"{tool_id}.{action}"
    if tool_id == "dataset_rag":
        if action in DATASET_RAG_READ_ACTIONS:
            return DATASET_RAG_READ_PERMISSION
        return DATASET_RAG_WRITE_PERMISSION
    if tool_id == "template_preview" and action in {"list", "query", "view"}:
        return "elt.read"
    if tool_id in {"template_preview", "document_template"}:
        return "elt.template.manage"
    if (
        tool_id == "excel_analysis"
        and action in {"read", "structure", "query", "aggregate", "statistics"}
    ) or tool_id == "excel_join_compare":
        return "tool.excel_analysis.read"
    fixed = PERMISSION_OVERRIDES.get(tool_id)
    if fixed is not None:
        return fixed
    return f"tool.{tool_id}.{action}"


def _cost_units(tool_id: str, action: str, risk: RiskLevel) -> int:
    override = TOOL_ACTION_COST_OVERRIDES.get((tool_id, action))
    if override is not None:
        return override
    if risk == "low":
        return DEFAULT_LOW_RISK_COST
    return DEFAULT_COST


def _aiopen_tool_risk(action: str) -> tuple[RiskLevel, bool]:
    if action in AIOPEN_LOW_RISK_ACTIONS:
        return cast("RiskLevel", AIOPEN_LOW_RISK), True
    return cast("RiskLevel", AIOPEN_DEFAULT_RISK), False


def _add_aiopen_tool_specs(specs: dict[tuple[str, str], ToolActionSpecV2]) -> None:
    try:
        from app.application.aiopen.definitions import TOOL_DEFINITIONS
    except RECOVERABLE_ERRORS:
        return

    output_schema = {
        "type": "object",
        "required": ["success"],
        "properties": {
            "success": {"type": "boolean"},
            "message": {"type": "string"},
            "code": {"type": "string"},
            "data": {},
            "routes": {"type": "array"},
            "sessions": {"type": "array"},
            "status_code": {"type": "integer"},
        },
    }
    for tool in TOOL_DEFINITIONS or []:
        if not isinstance(tool, dict):
            continue
        action = _normalize_tool_action(str(tool.get("name") or ""))
        if not action:
            continue
        input_schema = tool.get("inputSchema")
        if not isinstance(input_schema, dict):
            input_schema = {"type": "object", "properties": {}}
        input_schema = deepcopy(input_schema)
        raw_required = input_schema.get("required")
        required = list(raw_required) if isinstance(raw_required, list) else []
        required_params = [str(item) for item in required]
        risk, idempotent = _aiopen_tool_risk(action)
        fixture = _default_fixture("aiopen", action, input_schema, output_schema)
        if action == "api_catalog":
            fixture = [
                {
                    "name": "list_aiopen_catalog",
                    "input": {},
                    "output": {
                        "success": True,
                        "routes": [{"path": "/api/ai/chat", "enabled": True}],
                    },
                }
            ]
        elif action == "chat":
            fixture = [
                {
                    "name": "invoke_aiopen_chat",
                    "input": {"message": "你好", "request_id": "contract-aiopen-chat"},
                    "output": {"success": True, "data": {"reply": "你好"}},
                }
            ]
        elif action == "ui_upload":
            fixture = [
                {
                    "name": "upload_text_file",
                    "input": {
                        "selector": "input[type=file]",
                        "files": [
                            {
                                "name": "sample.txt",
                                "text": "AIOPEN upload sample",
                                "type": "text/plain",
                            }
                        ],
                    },
                    "output": {"success": True, "uploaded": ["sample.txt"]},
                }
            ]
        registered = specs.get(("aiopen", action))
        prior = registered or ToolActionSpecV2(
            tool_id="aiopen",
            action=action,
            risk=risk,
            permission=_special_permission("aiopen", action),
            cost_units=_cost_units("aiopen", action, risk),
            timeout_seconds=30,
            retry=dict(DEFAULT_RETRY),
            idempotent=idempotent,
            # api_catalog reads the live account's canonical capability projection.
            # Other low-risk AIOPEN actions still need explicit side-effect review.
            read_only=action == "api_catalog",
            required_params=required_params,
            availability="aiopen",
        )
        description = str(tool.get("description") or f"AIOPEN {action}")
        if (
            registered is not None
            and action.startswith("ui_")
            and prior.risk == "high"
            and not prior.read_only
        ):
            if "session_id" not in required_params:
                required_params.append("session_id")
            input_schema["required"] = list(required_params)
            properties = input_schema.setdefault("properties", {})
            properties["session_id"] = {
                **properties.get("session_id", {}),
                "type": "string",
                "minLength": 1,
                "pattern": r"[\s\S]*\S[\s\S]*",
                "description": "必须显式指定已绑定的屏幕会话，后续 ui_verify 使用完全相同的 session_id。",
            }
            from app.application.aiopen.agent_bridge import screen_verification_schema

            properties["verification"] = screen_verification_schema()
            description += (
                " Agent 写入要求：显式提供非空 session_id。动态动作必须提供同会话 verification"
                "（aiopen.ui_verify 参数），与动作一并审批冻结，宿主执行后独立回读；点击、上传的预期结果"
                "在执行前必须尚未成立。确定性多步计划也可通过 depends_on/next 无条件连接同会话后续"
                " ui_verify，计划不得包含 branches。页面核验仅证明可见状态，不代表外部业务已完成。"
            )
            for sample in fixture:
                sample["input"]["session_id"] = "screen-session-1"
        # The registry owns authority/retries; wire definitions only supply the
        # schema and guidance. Do not downgrade a high-risk registered UI write.
        specs[("aiopen", action)] = replace(
            prior,
            description=description,
            input_schema=deepcopy(input_schema),
            output_schema=deepcopy(output_schema),
            required_params=required_params,
            contract_samples=deepcopy(fixture),
        )


_TOOL_SPECS_CACHE: dict[tuple[str, str], ToolActionSpecV2] | None = None
_TOOL_SPECS_SOURCE: dict[str, Any] | None = None


def invalidate_tool_specs_cache() -> None:
    global _TOOL_SPECS_CACHE, _TOOL_SPECS_SOURCE
    _TOOL_SPECS_CACHE = None
    _TOOL_SPECS_SOURCE = None


def build_tool_specs_v2() -> dict[tuple[str, str], ToolActionSpecV2]:
    global _TOOL_SPECS_CACHE, _TOOL_SPECS_SOURCE
    from app.application.agent_orchestrator.tool_spec_data.input_schemas import (
        workbook_input_schemas,
    )
    from app.application.tools.mcp.registry import merge_mcp_tools
    from resources.config.risk_actions_loader import get_workflow_tools_from_registry

    registry = merge_mcp_tools(get_workflow_tools_from_registry())
    if _TOOL_SPECS_CACHE is not None and registry == _TOOL_SPECS_SOURCE:
        return _TOOL_SPECS_CACHE
    input_schemas = {**_SPECIAL_INPUT_SCHEMAS, **workbook_input_schemas()}
    specs: dict[tuple[str, str], ToolActionSpecV2] = {}
    for tool_id, tool_meta in registry.items():
        actions = tool_meta.get("actions") if isinstance(tool_meta, dict) else None
        if not isinstance(actions, dict):
            continue
        tool_description = str(tool_meta.get("description") or "")
        for action, action_meta in actions.items():
            if not isinstance(action_meta, dict):
                continue
            normalized_action = (
                str(action).strip()
                if str(tool_id).startswith("mcp__")
                else _normalize_tool_action(str(action or "view"))
            )
            if (str(tool_id), normalized_action) in specs:
                raise ValueError(f"Duplicate capability identity: {tool_id}.{normalized_action}")
            required = action_meta.get("required_params")
            required_params = [str(x) for x in required] if isinstance(required, list) else []
            risk = _risk_value(action_meta.get("risk"))
            declared_input = action_meta.get("input_schema")
            declared_output = action_meta.get("output_schema")
            input_schema = input_schemas.get(
                (str(tool_id), normalized_action),
                declared_input
                if isinstance(declared_input, dict)
                else _schema_from_required(required_params),
            )
            output_schema = _SPECIAL_OUTPUT_SCHEMAS.get(
                (str(tool_id), normalized_action),
                declared_output if isinstance(declared_output, dict) else _DEFAULT_OUTPUT_SCHEMA,
            )
            input_schema = deepcopy(input_schema)
            required_params = list(
                dict.fromkeys(
                    [*required_params, *(str(x) for x in input_schema.get("required") or [])]
                )
            )
            input_schema["required"] = list(required_params)
            contract_samples = (
                _SPECIAL_TOOL_CONTRACTS.get((str(tool_id), normalized_action))
                or action_meta.get("contract_samples")
                or _default_fixture(str(tool_id), normalized_action, input_schema, output_schema)
            )
            conditional_reads = action_meta.get("read_only_if_unset")
            description = str(action_meta.get("description") or tool_description)
            if str(tool_id) in {"excel_analysis", "excel_join_compare"}:
                description += (
                    " file_path 可直接使用当前账号的上传 ID/文件名或同原任务已核验产物 URI；"
                    "宿主按账号、租户和原文件哈希读取。read 返回 has_more 时用 next_offset 继续读取。"
                )
            if (str(tool_id), normalized_action) == ("excel_analysis", "read"):
                description += (
                    " 多个文件需要同时预览或盘点时，一次传 file_paths（最多 50 个），"
                    "返回每个文件的行数、列名与样本行；不要逐文件逐个调用。"
                )
            if (str(tool_id), normalized_action) == ("excel_analysis", "structure"):
                description += " 返回 sheet_names 工作表名列表及当前表的结构。按各表名传 sheet_name 获取完整工作簿结构。"
            if (str(tool_id), normalized_action) == ("employee", "execute"):
                from app.domain.workbook_write_contract import WORKBOOK_WRITER

                description += (
                    f" Excel 模板写入使用已安装受信员工 {WORKBOOK_WRITER}，"
                    "input.template_path 为当前账号上传 ID/文件名或同原任务已核验产物 URI；"
                    "input.plan 按下方精确 schema 提交，经过原审批、真实写出和独立 QC。"
                    "公式按文本保存，不能宣称数值已重算。先用 employee.list 查看可用员工。"
                )
            spec = ToolActionSpecV2(
                tool_id=str(tool_id),
                action=normalized_action,
                description=description,
                input_schema=deepcopy(input_schema),
                output_schema=deepcopy(output_schema),
                risk=risk,
                permission=str(
                    action_meta.get("permission")
                    or _special_permission(str(tool_id), normalized_action)
                ),
                cost_units=_cost_units(str(tool_id), normalized_action, risk),
                timeout_seconds=int(action_meta.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS),
                retry=dict(action_meta.get("retry") or DEFAULT_RETRY),
                idempotent=bool(action_meta.get("idempotent", False)),
                read_only=(
                    action_meta.get("read_only") is True
                    or (
                        str(tool_id) == "dataset_rag"
                        and normalized_action in DATASET_RAG_READ_ACTIONS
                    )
                ),
                read_only_if_unset=(
                    list(conditional_reads)
                    if isinstance(conditional_reads, list)
                    and all(isinstance(key, str) and key for key in conditional_reads)
                    else []
                ),
                required_params=required_params,
                availability=str(
                    action_meta.get("availability") or tool_meta.get("availability") or "shared"
                ),
                contract_samples=deepcopy(contract_samples),
                version=str(action_meta.get("version") or "2"),
                owner_mod_id=str(
                    action_meta.get("owner_mod_id") or tool_meta.get("owner_mod_id") or ""
                ),
                policy={
                    key: deepcopy(action_meta[key])
                    for key in (
                        "approval",
                        "compensate",
                        "required_any",
                        "action_class",
                        "requires_write_approval",
                        "provider_scope",
                        "data_scope",
                        "result_semantics",
                        "execution_alias",
                    )
                    if key in action_meta
                },
            )
            specs[(spec.tool_id, spec.action)] = spec
    _add_aiopen_tool_specs(specs)
    _TOOL_SPECS_CACHE = specs
    _TOOL_SPECS_SOURCE = deepcopy(registry)
    return specs


def get_tool_action_spec(tool_id: str, action: str) -> ToolActionSpecV2 | None:
    normalized_tool_id = str(tool_id or "").strip()
    normalized_action = (
        str(action).strip()
        if normalized_tool_id.startswith("mcp__")
        else _normalize_tool_action(str(action or "view"))
    )
    return build_tool_specs_v2().get((normalized_tool_id, normalized_action))


def execution_tool_identity(tool_id: str, action: str, params: dict[str, Any]) -> tuple[str, str]:
    """Resolve host-registered semantics without rewriting approvals or durable claim keys."""
    spec = get_tool_action_spec(tool_id, action)
    if spec is None:
        return tool_id, action
    alias = spec.policy.get("execution_alias")
    if isinstance(alias, dict):
        when_param = alias.get("when_param")
        selector = params.get(when_param) if isinstance(when_param, str) else None
        if isinstance(selector, str) and selector.strip():
            target = get_tool_action_spec(alias["tool_id"], alias["action"])
            if target is None:
                raise ValueError("Registered execution alias has no target contract")
            return target.tool_id, target.action
    return spec.tool_id, spec.action


def _validate_input_schema(spec: ToolActionSpecV2, params: dict[str, Any]) -> tuple[bool, str]:
    return _validate_input_schema_with_references(
        spec, params, allow_references_from=None, allow_missing_fields=None
    )


def _validate_input_schema_with_references(
    spec: ToolActionSpecV2,
    params: dict[str, Any],
    *,
    allow_references_from: set[str] | frozenset[str] | None,
    allow_missing_fields: set[str] | frozenset[str] | None = None,
) -> tuple[bool, str]:
    from app.application.agent_orchestrator.param_references import (
        host_reference_params,
        unresolved_placeholders,
    )

    params = host_reference_params(spec.tool_id, spec.action, params)[0]
    has_references = bool(unresolved_placeholders(params))
    if has_references and allow_references_from is None:
        return False, "参数含有尚未解析的前序结果引用"
    from app.application.shipment_inputs import missing_shipment_call_fields

    # Domain-specific cross-field checks need concrete values. Defer only those
    # checks that depend on a reference; the full JSON shape is still checked now.
    defer_domain_checks = has_references or bool(allow_missing_fields)
    missing = (
        []
        if defer_domain_checks
        else missing_shipment_call_fields(spec.tool_id, spec.action, params)
    )
    if missing:
        return False, "缺少有效出货参数：" + "、".join(missing)
    if (spec.tool_id, spec.action) == ("shipment_records", "create") and "purchase_unit" in params:
        params["unit_name"] = params.get("unit_name") or params["purchase_unit"]
    if not defer_domain_checks and (spec.tool_id, spec.action) == ("inventory", "stock_in"):
        from app.domain.app_pure.inventory_inputs import validate_stock_in_request

        try:
            validate_stock_in_request(params)
        except ValueError as exc:
            return False, str(exc)
    if (
        not defer_domain_checks
        and spec.tool_id == "sales"
        and spec.action in {"quote", "create_order"}
    ):
        from app.application.sales_quote_inputs import validated_quote_request

        try:
            validated_quote_request(params)
        except ValueError as exc:
            return False, str(exc)
    return _validate_input_payload(
        spec.input_schema or {},
        params,
        allow_references_from=allow_references_from,
        allow_missing_fields=allow_missing_fields,
    )


def validate_tool_result(
    tool_id: str,
    action: str,
    result: dict[str, Any] | None,
) -> ToolValidationResult:
    normalized_tool_id = str(tool_id or "").strip()
    normalized_action = (
        str(action).strip()
        if normalized_tool_id.startswith("mcp__")
        else _normalize_tool_action(str(action or "view"))
    )
    spec = get_tool_action_spec(normalized_tool_id, normalized_action)
    if spec is None:
        return ToolValidationResult(
            ok=False,
            tool_id=normalized_tool_id,
            action=normalized_action,
            error_code="unknown_tool_action",
            message=f"未注册的工具动作: {normalized_tool_id}.{normalized_action}",
        )

    payload = dict(result or {})
    ok, message = _validate_schema_payload(spec.output_schema or {}, payload, subject="工具输出")
    if not ok:
        return ToolValidationResult(
            ok=False,
            tool_id=normalized_tool_id,
            action=normalized_action,
            spec=spec,
            error_code="output_schema_validation_failed",
            message=message,
        )
    return ToolValidationResult(
        ok=True,
        tool_id=normalized_tool_id,
        action=normalized_action,
        spec=spec,
    )


def validate_tool_spec_fixtures() -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {}
    for (tool_id, action), spec in build_tool_specs_v2().items():
        key = f"{tool_id}.{action}"
        if not spec.contract_samples:
            errors.setdefault(key, []).append("missing contract_samples")
            continue
        for index, fixture in enumerate(spec.contract_samples):
            name = str(fixture.get("name") or f"fixture_{index}")
            input_payload = fixture.get("input")
            if not isinstance(input_payload, dict):
                errors.setdefault(key, []).append(f"{name}: input must be object")
                continue
            input_result = validate_tool_call(tool_id, action, input_payload)
            if not input_result.ok:
                errors.setdefault(key, []).append(
                    f"{name}: input {input_result.error_code}: {input_result.message}"
                )
            output_payload = fixture.get("output")
            if not isinstance(output_payload, dict):
                errors.setdefault(key, []).append(f"{name}: output must be object")
                continue
            output_result = validate_tool_result(tool_id, action, output_payload)
            if not output_result.ok:
                errors.setdefault(key, []).append(
                    f"{name}: output {output_result.error_code}: {output_result.message}"
                )
    return errors


def validate_tool_call(
    tool_id: str,
    action: str,
    params: dict[str, Any] | None,
    *,
    allow_references_from: set[str] | frozenset[str] | None = None,
    allow_missing_fields: set[str] | frozenset[str] | None = None,
    resolved_spec: ToolActionSpecV2 | None = None,
) -> ToolValidationResult:
    normalized_tool_id = str(tool_id or "").strip()
    if params is not None and not isinstance(params, dict):
        return ToolValidationResult(
            ok=False,
            tool_id=normalized_tool_id,
            action=str(action or ""),
            error_code="schema_validation_failed",
            message="工具参数必须是 object",
        )
    normalized_action = (
        str(action).strip()
        if normalized_tool_id.startswith("mcp__")
        else _normalize_tool_action(str(action or "view"), dict(params or {}))
    )
    spec = resolved_spec or get_tool_action_spec(normalized_tool_id, normalized_action)
    if spec is None or (spec.tool_id, spec.action) != (normalized_tool_id, normalized_action):
        return ToolValidationResult(
            ok=False,
            tool_id=normalized_tool_id,
            action=normalized_action,
            error_code="unknown_tool_action",
            message=f"未注册的工具动作: {normalized_tool_id}.{normalized_action}",
        )

    payload = deepcopy(params or {})
    if spec.tool_id == "business_db" and any(k in payload for k in ("sql", "raw_sql", "query_sql")):
        return ToolValidationResult(
            ok=False,
            tool_id=normalized_tool_id,
            action=normalized_action,
            spec=spec,
            error_code="unsafe_raw_sql",
            message="business_db 不接受任意 SQL，请使用 entity/operation/payload。",
        )

    ok, message = (
        _validate_input_schema(spec, payload)
        if allow_references_from is None and not allow_missing_fields
        else _validate_input_schema_with_references(
            spec,
            payload,
            allow_references_from=allow_references_from,
            allow_missing_fields=allow_missing_fields,
        )
    )
    if not ok:
        return ToolValidationResult(
            ok=False,
            tool_id=normalized_tool_id,
            action=normalized_action,
            spec=spec,
            error_code="schema_validation_failed",
            message=message,
        )
    return ToolValidationResult(
        ok=True,
        tool_id=normalized_tool_id,
        action=normalized_action,
        spec=spec,
        normalized_params=payload,
    )
