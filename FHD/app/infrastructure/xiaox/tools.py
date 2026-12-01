"""Thin MCP-to-business-task bridge using the authoritative tool contracts.

The server creates operation identities, restores the bound principal per call,
and returns existing durable receipts. No model-supplied flag grants approval.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import utc_now_iso
from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.application.agent_orchestrator.tool_spec import (
    ToolActionSpecV2,
    get_tool_action_spec,
    validate_schema_object,
    validate_tool_call,
)
from app.application.agent_orchestrator.unified_task import create_unified_task
from app.domain.workbook_write_contract import (
    WORKBOOK_READER,
    WORKBOOK_WRITE_REVIEW,
    WORKBOOK_WRITER,
)
from app.infrastructure.xiaox.binding import (
    XiaoxBinding,
    XiaoxBindingError,
    XiaoxBindingStore,
    canonical_digest,
)
from app.infrastructure.xiaox.receipts import read_call_receipt
from app.infrastructure.xiaox.tool_names import DIRECT_ACTION_TOOLS, XIAOX_TOOL_NAMES
from app.infrastructure.xiaox.tool_schemas import (
    action_schema_violation as action_schema_violation,
)
from app.infrastructure.xiaox.tool_schemas import (
    action_schema_violations,
    normalize_schema_numbers,
    normalize_workbook_input,
)
from app.infrastructure.xiaox.tool_schemas import (
    mcp_tool_definitions as mcp_tool_definitions,
)
from app.infrastructure.xiaox.tool_schemas import (
    schema_violation as schema_violation,
)
from app.utils.operational_errors import BOUNDARY_ERRORS

if TYPE_CHECKING:
    from mcp.types import Tool

_CONTROL_TOOLS = frozenset({"conversation", "clarify"})
ArgumentViolations = list[dict[str, str | int | float | list[str]]]
logger = logging.getLogger(__name__)
_NAVIGATION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}")
_NAVIGATION_LABEL = re.compile(r"[\w ·&/()（）【】、，+\-]{1,80}")


def desktop_navigation_items(value: object) -> list[dict[str, Any]]:
    """Bound display metadata from this renderer turn before saving the run."""
    items: dict[str, dict[str, Any]] = {}
    for row in value[:128] if isinstance(value, list) else ():
        if not isinstance(row, dict) or row.keys() != {"id", "label", "kind", "breadcrumb"}:
            continue
        key, label, kind, parents = (row[k] for k in ("id", "label", "kind", "breadcrumb"))
        if not isinstance(key, str) or not _NAVIGATION_ID.fullmatch(key) or key in items:
            continue
        if kind not in ("page", "user_action") or not isinstance(parents, list) or len(parents) > 6:
            continue
        if all(
            isinstance(s, str) and s.strip() and _NAVIGATION_LABEL.fullmatch(s) and "//" not in s
            for s in [label, *parents]
        ):
            items[key] = {"id": key, "kind": kind, "label": label, "breadcrumb": parents.copy()}
    return list(items.values())


# These contracts use run_id to select an existing business object. The host's
# current execution identity remains exclusively in the bound runtime context.
_BUSINESS_RUN_TARGETS = frozenset(
    {("elt_import", "preview"), ("elt_import", "execute"), ("enterprise_cognition", "evaluate")}
)
_AUTHORITY_KEYS = frozenset(
    {
        "tenant_id",
        "user_id",
        "actor_id",
        "local_user_id",
        "mod_id",
        "active_mod_id",
        "approved",
        "human_approved",
        "approved_by",
        "approved_step_id",
        "auto_approve",
        "skip_approval",
        "approval_id",
        "approval_grant",
        "approval_request_id",
        "approval_receipt",
        "permissions",
        "permission",
        "runtime_context",
        "employee_tool_allowlist",
        "system_prompt",
        "tool_schema_digest",
        "idempotency_key",
        "business_action_id",
        "call_id",
        "tool_call_id",
        "step_id",
        "node_id",
        "task_id",
        "parent_run_id",
        "run_id",
    }
)


class XiaoxToolBridge:
    def __init__(
        self,
        store: XiaoxBindingStore,
        orchestrator: AgentOrchestrator | None = None,
        *,
        gate: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
        run_id: str | None = None,
    ) -> None:
        self.store = store
        self.orchestrator = orchestrator or AgentOrchestrator(repository=store.repository)
        self.gate = gate
        self.run_id = run_id

    def _check_gate(self, binding: XiaoxBinding, spec: ToolActionSpecV2, params: dict) -> None:
        from app.application.enterprise_cognition.execution import validate_goal_action
        from app.application.enterprise_cognition.goals import GoalBindingError

        try:
            validate_goal_action(
                binding.context,
                spec.tool_id,
                spec.action,
                params,
                read_only=spec.is_read_only_call(params),
            )
        except GoalBindingError as exc:
            raise XiaoxBindingError("goal_scope_denied", str(exc)) from exc
        if self.gate is None:
            if (binding.metadata.get("runtime_config") or {}).get("gate_required"):
                raise XiaoxBindingError("gate_required", "原员工工作空间授权必须恢复后才能执行")
            return
        from app.utils.operational_errors import RECOVERABLE_ERRORS

        try:
            verdict = self.gate(spec.tool_id, spec.action, copy.deepcopy(params))
        except RECOVERABLE_ERRORS as exc:
            raise XiaoxBindingError("gate_denied", "员工工具授权检查失败，未执行") from exc
        if not isinstance(verdict, dict) or verdict.get("ok") is not True:
            reason = (
                str(verdict.get("reason") or "员工工具授权拒绝")
                if isinstance(verdict, dict)
                else "员工工具授权结果无效"
            )
            raise XiaoxBindingError("gate_denied", reason)

    @staticmethod
    def _allowed(spec: ToolActionSpecV2, binding: XiaoxBinding, params=None) -> bool:
        if spec.tool_id in _CONTROL_TOOLS:
            return False
        if (spec.tool_id, spec.action) == ("conversation_history", "read_attachment"):
            from app.application.agent_runtime.conversation_attachments import (
                recalled_conversation_uploads,
            )

            goal = binding.run.metadata.get("runtime_goal_contract") or {}
            request = goal.get("request") or {}
            if not any(
                item.get("source") == "owned_elt_upload" for item in request.get("attachments", [])
            ) and not recalled_conversation_uploads(request):
                return False
        if spec.tool_id == "aiopen":
            from app.application.aiopen.agent_bridge import supports_aiopen_step

            if not supports_aiopen_step(spec.action):
                return False
        allowlist = binding.metadata.get("allowed_actions")
        if allowlist is not None and f"{spec.tool_id}.{spec.action}" not in allowlist:
            return False
        return actor_tool_denial(spec.tool_id, spec.action, binding.context, params or {}) is None

    @contextmanager
    def _scope(self, token: str) -> Iterator[XiaoxBinding]:
        with self.store.scope(token, "mcp") as binding:
            if self.run_id is not None and binding.run_id != self.run_id:
                raise XiaoxBindingError("scope_conflict", "运行凭据不属于此工具入口")
            yield binding

    @classmethod
    def visible_actions(
        cls,
        binding: XiaoxBinding,
        words: list[str],
        *,
        only_actions: set[tuple[str, str]] | None = None,
    ) -> Iterator[ToolActionSpecV2]:
        from app.application.capability_catalog import authorized_tool_specs

        allowed_actions = binding.metadata.get("allowed_actions")
        candidates = None
        if allowed_actions is not None or only_actions is not None or words:
            from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2

            allowed = set(allowed_actions) if allowed_actions is not None else None
            candidates = {
                key: spec
                for key, spec in build_tool_specs_v2().items()
                if (allowed is None or f"{key[0]}.{key[1]}" in allowed)
                and (only_actions is None or key in only_actions)
                and (
                    not words
                    or any(
                        word in f"{spec.tool_id}.{spec.action} {spec.description}".casefold()
                        for word in words
                    )
                )
            }
            if not candidates:
                return
        specs = authorized_tool_specs(binding.context, include_aiopen=True, specs=candidates)
        for _, spec in sorted(specs.items()):
            if cls._allowed(spec, binding):
                yield spec

    def list_tool_definitions(self, token: str) -> list[Tool]:
        with self._scope(token) as binding:
            # Generic discovery/dispatch already checks live authority on every
            # call. Startup only needs the three native wrapper schemas, rather
            # than authorizing the whole enterprise catalog inside thread/start.
            dynamic = binding.metadata.get("allowed_actions") is None
            return mcp_tool_definitions(
                (
                    (spec.tool_id, spec.action)
                    for spec in self.visible_actions(
                        binding,
                        [],
                        only_actions={*DIRECT_ACTION_TOOLS.values(), ("employee", "execute")}
                        if dynamic
                        else None,
                    )
                ),
                dynamic_discovery=dynamic,
            )

    @staticmethod
    def _check_arguments(arguments: dict[str, Any]) -> None:
        if not isinstance(arguments, dict):
            raise XiaoxBindingError("invalid_arguments", "工具参数必须是对象")
        try:
            size = len(json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode())
        except (TypeError, ValueError, RecursionError) as exc:
            raise XiaoxBindingError("invalid_arguments", "工具参数必须是有效的 JSON 对象") from exc
        if size > 256_000:
            raise XiaoxBindingError("invalid_arguments", "业务参数过大，请使用已归档文件引用")

    def invoke(
        self,
        token: str,
        name: str,
        arguments: dict[str, Any],
        validate_arguments: Callable[[dict[str, Any]], ArgumentViolations] | None = None,
    ) -> dict[str, Any]:
        self._check_arguments(arguments)
        with self._scope(token) as binding:
            if name not in XIAOX_TOOL_NAMES:
                raise XiaoxBindingError("unknown_tool", "工具不属于当前运行接口")
            if binding.metadata.get("receipt_only_analysis"):
                from app.infrastructure.xiaox.receipt_projection import frozen_analysis_receipts

                receipts = frozen_analysis_receipts(binding.metadata)
                key = arguments.get("call_id")
                if name == "task_evidence" and isinstance(key, str) and key in receipts:
                    return receipts[key]["receipt"]
                raise XiaoxBindingError("evidence_only", "本轮只允许查看原已核验回执")
            arguments = self._normalize_workbook_arguments(binding, name, arguments)
            violations = validate_arguments(arguments)[:16] if validate_arguments else []
            if name == "execute_action" and isinstance(arguments.get("params"), dict):
                self.action_parameters(arguments)
            binding = self.store.admit_tool_invocation(
                binding.run_id, name, arguments, generation=binding.metadata["generation"]
            )
            if not violations and (name == "execute_employee" or name in DIRECT_ACTION_TOOLS):
                tool_id, action = (
                    ("employee", "execute")
                    if name == "execute_employee"
                    else DIRECT_ACTION_TOOLS[name]
                )
                arguments = {
                    "tool_id": tool_id,
                    "action": action,
                    "call_id": arguments.get("call_id"),
                    "schema_digest": arguments.get("schema_digest"),
                    "params": {
                        key: value
                        for key, value in arguments.items()
                        if key not in {"call_id", "schema_digest"}
                    },
                }
                name = "execute_action"
            # Execute and observe the same canonical action. Switching between
            # native and generic envelopes cannot disguise unchanged business results.
            result = (
                {
                    "success": False,
                    "verified": False,
                    "status": "not_started",
                    "error_code": "invalid_arguments",
                    "message": "工具参数不满足已发布的能力契约",
                    "schema_violation": violations[0],
                    "schema_violations": violations,
                }
                if violations
                else self._invoke_bound(binding, name, arguments)
            )
            self.store.observe_tool_result(
                binding.run_id,
                name,
                arguments,
                result,
                generation=binding.metadata["generation"],
            )
            return result

    @staticmethod
    def _normalize_workbook_arguments(
        binding: XiaoxBinding, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        direct = name == "execute_employee"
        if not direct and (
            name != "execute_action"
            or (arguments.get("tool_id"), arguments.get("action")) != ("employee", "execute")
        ):
            return arguments
        params = arguments if direct else arguments.get("params")
        from app.application.agent_orchestrator.verification_workbook import is_workbook_write
        from app.application.agent_runtime.conversation_attachments import (
            original_conversation_uploads,
        )

        if not isinstance(params, dict) or not is_workbook_write(params):
            return arguments
        workbook_input = params.get("input")
        if not isinstance(workbook_input, dict):
            return arguments
        if "template_path" not in workbook_input:
            sources = {
                item.upload_id
                for item in original_conversation_uploads(binding.run)
                if item.name.lower().endswith((".xlsx", ".xlsm"))
            }
            if len(sources) == 1:
                workbook_input = {**workbook_input, "template_path": next(iter(sources))}
        normalized = {**params, "input": normalize_workbook_input(workbook_input)}
        return normalized if direct else {**arguments, "params": normalized}

    def _invoke_bound(
        self, binding: XiaoxBinding, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if name == "capability_search":
            words = str(arguments.get("query") or "").strip().casefold()[:200].split()
            limit = arguments.get("limit", 12)
            offset = arguments.get("offset", 0)
            if type(limit) is not int or not 1 <= limit <= 30:
                raise XiaoxBindingError("invalid_arguments", "能力检索数量必须为 1 至 30")
            if type(offset) is not int or offset < 0:
                raise XiaoxBindingError("invalid_arguments", "能力检索起点必须为非负整数")
            matches = [
                {
                    "tool_id": spec.tool_id,
                    "action": spec.action,
                    "description": spec.description,
                    "read_only": spec.read_only,
                }
                for spec in self.visible_actions(binding, words)
            ]
            if words:
                matches.sort(
                    key=lambda row: (
                        -sum(
                            word
                            in f"{row['tool_id']}.{row['action']} {row['description']}".casefold()
                            for word in words
                        ),
                        row["tool_id"],
                        row["action"],
                    )
                )
            end = offset + limit
            # These are display-only rows from this run's renderer. Describe and
            # _execute resolve exclusive authority from the server tool catalog.
            navigation = [
                row
                for row in desktop_navigation_items(binding.context.get("desktop_navigation"))
                if all(
                    word in " ".join([row["id"], *row["breadcrumb"], row["label"]]).casefold()
                    for word in words
                )
            ]
            return {
                "success": True,
                "capabilities": matches[offset:end],
                "total": len(matches),
                "next_offset": end if end < len(matches) else None,
                "desktop_navigation": navigation[offset:end],
                "navigation_next_offset": end if end < len(navigation) else None,
            }
        if name == "capability_describe":
            spec = self.authorized_action_spec(binding, arguments)
            return {
                "success": True,
                "capability": {
                    "tool_id": spec.tool_id,
                    "action": spec.action,
                    "description": spec.description,
                    "input_schema": spec.input_schema,
                    "output_schema": spec.output_schema,
                    "schema_digest": spec.schema_digest,
                    "read_only": spec.read_only,
                    "read_only_if_unset": spec.read_only_if_unset,
                    "risk": spec.risk,
                    "idempotent": spec.idempotent,
                    "required_params": spec.required_params,
                    "timeout_seconds": spec.timeout_seconds,
                    "approval_required": spec.approval_required,
                },
            }
        if name == "request_input":
            question = arguments.get("question")
            if not isinstance(question, str) or not question.strip() or len(question) > 4000:
                raise XiaoxBindingError("invalid_arguments", "请提供明确的待补充问题")
            self.store.update(
                binding.run_id,
                lambda run, metadata: metadata.update(
                    waiting_input={"question": question.strip(), "created_at": utc_now_iso()}
                ),
                generation=binding.metadata["generation"],
            )
            return {
                "success": False,
                "needs_user_input": True,
                "status": "waiting_user",
                "question": question.strip(),
                "verified": False,
            }
        if name == "task_evidence":
            return self._evidence(binding, str(arguments.get("call_id") or ""))
        if name == "task_recovery_context":
            from app.infrastructure.xiaox.plan_revisions import recovery_context

            return recovery_context(self, binding, str(arguments.get("call_id") or ""))
        if name == "revise_task_plan":
            from app.infrastructure.xiaox.plan_revisions import submit_revision

            return submit_revision(self, binding, arguments)
        if name == "propose_task_strategies":
            from app.infrastructure.xiaox.strategy_proposals import propose_strategies

            return propose_strategies(self, binding, arguments)
        if name in {"execute_action", "repair_workbook_formula"}:
            from app.application.tool_execution_deadline import invocation_deadline

            # The MCP server thread predates begin_active. Restore its
            # current SQL budget instead of inheriting stale thread state
            # or accepting a model-supplied deadline field.
            active = (
                binding.metadata.get("active_started_at") is not None
                and "deadline_at" in binding.metadata
            )
            budget = (
                invocation_deadline(
                    time.monotonic()
                    + max(0.0, float(binding.metadata["deadline_at"]) - time.time())
                )
                if active
                else nullcontext()
            )
            with budget:
                if name == "repair_workbook_formula":
                    return self._repair_workbook_formula(binding, arguments)
                return self._execute(binding, arguments)
        raise XiaoxBindingError("unknown_tool", "工具不属于当前运行接口")

    @staticmethod
    def authorized_action_spec(binding: XiaoxBinding, args: dict[str, Any]) -> ToolActionSpecV2:
        """Resolve the same live actor contract for discovery, plan review and execution."""
        from app.application.capability_catalog import authorized_tool_specs

        spec = get_tool_action_spec(str(args.get("tool_id") or ""), str(args.get("action") or ""))
        if spec is not None:
            action_key = (spec.tool_id, spec.action)
            spec = authorized_tool_specs(
                binding.context, include_aiopen=True, specs={action_key: spec}
            ).get(action_key)
        if spec is None or not XiaoxToolBridge._allowed(spec, binding, args.get("params")):
            raise XiaoxBindingError("permission_denied", "当前账号或员工未获授权使用该能力")
        return spec

    def _evidence(self, binding: XiaoxBinding, call_id: str) -> dict[str, Any]:
        binding = self.store.check_current(
            binding.run_id, generation=binding.metadata["generation"]
        )
        call = binding.metadata.get("calls", {}).get(call_id)
        if call is None:
            raise XiaoxBindingError("call_missing", "本次运行没有该工具调用")
        if (call.get("tool_id"), call.get("action")) != ("xcmax_workflow", "execute"):
            self.authorized_action_spec(binding, call)
        receipt = read_call_receipt(self.store, binding, call)
        saved = self.store.record_call(
            binding.run_id, call_id, child_run_id=receipt.get("run_id", ""), receipt=receipt
        )
        return dict(saved.metadata["calls"][call_id]["receipt"])

    @staticmethod
    def action_parameters(args: dict[str, Any]) -> dict[str, Any]:
        """Reject caller-supplied authority on both proposed and executable actions."""
        params = args.get("params")
        if not isinstance(params, dict):
            raise XiaoxBindingError("invalid_arguments", "业务参数必须是对象")
        business_run_target = (
            str(args.get("tool_id") or ""),
            str(args.get("action") or ""),
        ) in _BUSINESS_RUN_TARGETS
        if any(
            str(key).startswith("_")
            or (key in _AUTHORITY_KEYS and not (key == "run_id" and business_run_target))
            for key in params
        ):
            raise XiaoxBindingError("identity_override", "模型不得提交身份、授权或执行控制字段")
        return params

    def _repair_workbook_formula(
        self, binding: XiaoxBinding, args: dict[str, Any]
    ) -> dict[str, Any]:
        repair_id, formula = args.get("repair_id"), args.get("formula")
        if set(args) != {"repair_id", "formula"} or not (
            isinstance(repair_id, str)
            and isinstance(formula, str)
            and 2 <= len(formula) <= 8192
            and formula.startswith("=")
        ):
            raise XiaoxBindingError("invalid_arguments", "单格修复只接受 repair_id 和公式文本")

        def select(run, metadata):
            pending = metadata.get("workbook_formula_repair") or {}
            if pending.get("id") != repair_id or pending.get("goal") != run.metadata.get(
                "runtime_goal_digest"
            ):
                raise XiaoxBindingError(
                    "formula_repair_stale", "公式修复目标已变化，请核对当前单元格"
                )
            if pending.setdefault("candidate", formula) != formula:
                raise XiaoxBindingError("formula_repair_conflict", "该修正正在核验，请保留原修正")

        binding = self.store.update(
            binding.run_id, select, generation=binding.metadata["generation"]
        )
        pending = binding.metadata["workbook_formula_repair"]
        frozen = copy.deepcopy(pending["base"])
        plan = frozen["params"]["input"]["plan"]
        for phase, index, value in [*pending["edits"], [*pending["cell_index"], formula]]:
            plan["phases"][phase]["writes"][index]["formula"] = value
        self._check_arguments(frozen)
        return self._execute(binding, frozen, formula_repair_id=repair_id)

    def _freeze_formula_repair(self, binding, args, exc, formula_repair_id):
        def freeze(run, metadata):
            pending = metadata.get("workbook_formula_repair")
            if pending and pending["base"]["call_id"] not in metadata.get("calls", {}):
                if pending["id"] != formula_repair_id:
                    return
                pending["edits"].append([*pending["cell_index"], pending.pop("candidate")])
            else:
                pending = {"base": copy.deepcopy(args), "edits": [], "errors": []}
                metadata["workbook_formula_repair"] = pending
            key = [exc.phase, exc.index, exc.reason]
            repair_id = canonical_digest([run.run_id, args["call_id"], key, len(pending["errors"])])
            pending.update(
                id=repair_id,
                goal=run.metadata.get("runtime_goal_digest"),
                cell_index=[exc.phase, exc.index],
                result={
                    "success": False,
                    "verified": False,
                    "status": "not_started",
                    "error_code": "workbook_formula_syntax_invalid",
                    "message": str(exc),
                    "field_path": exc.field_path,
                    "sheet": exc.sheet,
                    "cell": exc.cell,
                    "next_call": {
                        "name": "repair_workbook_formula",
                        "arguments": {"repair_id": repair_id},
                        "invalid_formula": exc.formula,
                    },
                },
            )
            if key in pending["errors"]:
                message = f"{exc}。重复同一错误，已停止写入。"
                stop = "react_workbook_formula_repeated"
                metadata["tool_call_limit"] = {"reason": stop, "message": message}
                pending["result"].pop("next_call")
                pending["result"].update(error_code=stop, message=message)
                run.add_event("runtime.tool.stopped", message, {"reason": stop, "cell": exc.cell})
            else:
                pending["errors"].append(key)

        saved = self.store.update(binding.run_id, freeze, generation=binding.metadata["generation"])
        return saved.metadata["workbook_formula_repair"]["result"]

    def _execute(
        self, binding: XiaoxBinding, args: dict[str, Any], *, formula_repair_id: str | None = None
    ) -> dict[str, Any]:
        params = self.action_parameters(args)
        spec = self.authorized_action_spec(binding, args)
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
        from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY, deny_reason

        if spec.tool_id == "excel_analysis" and spec.action in {"query", "aggregate", "statistics"}:
            from jsonschema import Draft202012Validator

            from app.application.agent_runtime.conversation_attachments import (
                original_conversation_uploads,
            )
            from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

            params = dict(params)
            if (
                "header_row" not in params
                and params.get("sheet_name")
                and any(
                    item.upload_id == params.get("file_path")
                    for item in original_conversation_uploads(binding.run)
                )
            ):
                headers = {
                    previous["header_row"]
                    for row in (binding.metadata.get("calls") or {}).values()
                    if row.get("tool_id") == spec.tool_id
                    and row.get("action") == "read"
                    and (previous := row.get("params") or {}).get("file_path")
                    == params["file_path"]
                    and previous.get("sheet_name") == params["sheet_name"]
                    and type(previous.get("header_row")) is int
                    and receipt_verified(row)
                }
                if len(headers) == 1:
                    params["header_row"] = next(iter(headers))
            metric = params.get("metrics")
            if spec.action == "aggregate" and isinstance(metric, dict) and "op" in metric:
                params["metrics"] = [metric]
            params = normalize_schema_numbers(params, Draft202012Validator(spec.input_schema))
            args = {**args, "params": params}
        blocked = deny_reason(
            binding.context.get(CONTEXT_KEY),
            spec.tool_id,
            spec.action,
            params,
            lookup_spec=get_tool_action_spec,
        )
        if blocked:
            # Refuse before claiming the call, so plan mode cannot mint a child task
            # or an approval that a later turn could resume.
            return {
                "success": False,
                "verified": False,
                "status": "not_started",
                "error_code": "execution_mode_plan_blocked",
                "message": blocked,
            }
        self._check_schema(spec, args)
        validation = validate_tool_call(spec.tool_id, spec.action, params)
        schema_valid, _ = validate_schema_object(spec.input_schema, params)
        violations = action_schema_violations(spec, params)
        if not validation.ok or not schema_valid or violations:
            error_code = validation.error_code or "schema_validation_failed"
            return {
                "success": False,
                "verified": False,
                "status": "not_started",
                "error_code": error_code,
                "message": (
                    "参数未通过校验，请按当前 input_schema 修正。"
                    if error_code == "schema_validation_failed"
                    else validation.message
                ),
                **(
                    {"schema_violation": violations[0], "schema_violations": violations}
                    if violations
                    else {}
                ),
            }
        if spec.tool_id == "aiopen" and not spec.is_read_only_call(params):
            from app.application.aiopen.agent_bridge import inline_verification

            if not inline_verification(params):
                return {
                    "success": False,
                    "verified": False,
                    "status": "not_started",
                    "error_code": "verification_required",
                    "message": "请先提供同 session_id 的明确 verification 后置条件；本次未执行。",
                }
        self._check_gate(binding, spec, params)
        call_id = args.get("call_id")
        if not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 160:
            raise XiaoxBindingError("invalid_call", "工具调用标识无效")
        safe_read = spec.is_read_only_call(params) and spec.risk == "low"
        review, approval_preview = {}, ""
        isolated_artifact = False
        if (spec.tool_id, spec.action) == ("employee", "execute"):
            from app.application.agent_orchestrator.verification_development import (
                trusted_development_reader,
            )
            from app.application.agent_orchestrator.verification_workbook import (
                WorkbookFormulaSyntaxError,
                WorkbookPlanError,
                review_workbook_write,
                scoped_workbook_employee,
                trusted_workbook_reader,
            )

            if trusted_development_reader(params):
                safe_read = True
            workbook_employee = scoped_workbook_employee(params)
            pending = binding.metadata.get("workbook_formula_repair")
            if (
                workbook_employee == WORKBOOK_WRITER
                and pending
                and pending["base"]["call_id"] not in binding.metadata.get("calls", {})
                and pending["id"] != formula_repair_id
            ):
                return pending["result"]
            if workbook_employee == WORKBOOK_READER:
                isolated_artifact = trusted_workbook_reader(params)
                # The signed reader only inspects the caller-owned upload; it
                # creates no business write and needs no write approval card.
                safe_read = isolated_artifact
            fingerprint = canonical_digest(
                {"tool_id": spec.tool_id, "action": spec.action, "params": params}
            )
            if workbook_employee == WORKBOOK_WRITER and not any(
                call.get("fingerprint") == fingerprint
                for call in binding.metadata.get("calls", {}).values()
            ):
                context = self._child_context(binding, {"child_task_id": ""})
                try:
                    review_params = copy.deepcopy(params)
                    source = review_params["input"]["template_path"]
                    recalled_sha = None
                    if source.startswith("conversation-upload:"):
                        from app.application.agent_runtime.conversation_attachments import (
                            bound_conversation_upload,
                        )

                        # Preflight has no registered child yet. Resolve only the
                        # parent's frozen selection; dispatch still uses the original
                        # reference and the SQL child/call authorization checks.
                        upload = bound_conversation_upload(source, binding.run, binding.context)
                        assert upload is not None
                        recalled_sha = upload.sha256
                        review_params["input"]["template_path"] = upload.upload_id
                        context = {**context, "attachment_upload_ids": [upload.upload_id]}
                    reviewed, changes = review_workbook_write(review_params, context)
                    if recalled_sha is not None and reviewed["template_sha256"] != recalled_sha:
                        raise WorkbookPlanError("原会话模板内容已变化，请重新上传原件")
                except WorkbookFormulaSyntaxError as exc:
                    return self._freeze_formula_repair(binding, args, exc, formula_repair_id)
                except WorkbookPlanError as exc:
                    return {
                        "success": False,
                        "verified": False,
                        "status": "not_started",
                        "error_code": "workbook_plan_invalid",
                        "message": str(exc),
                    }
                except (OSError, ValueError):
                    return {
                        "success": False,
                        "verified": False,
                        "status": "not_started",
                        "error_code": "workbook_plan_review_failed",
                        "message": "无法在原工作簿中核验这份计划。请检查附件和相应工作表范围。",
                    }
                review[WORKBOOK_WRITE_REVIEW] = reviewed
                isolated_artifact = True
                if changes:
                    approval_preview = "确认工作簿数据修改\n" + "\n".join(
                        f"{change['sheet']} · {change['ref']}  "
                        f"{json.dumps(change['before'][1], ensure_ascii=False, default=str)} → "
                        f"{json.dumps(change['after'][1], ensure_ascii=False, default=str)}"
                        for change in changes
                    )
        call, created = self.store.claim_call(
            binding.run_id,
            call_id,
            tool_id=spec.tool_id,
            action=spec.action,
            params=params,
            read_only=safe_read,
            generation=binding.metadata["generation"],
            cost_units=spec.cost_units,
            isolated_artifact=isolated_artifact,
            formula_repair_id=formula_repair_id,
        )
        if not created:
            return self._evidence(self.store.get(binding.run_id), call_id)
        context = self._child_context(binding, call)
        context.update(review)
        context["task_title"] = f"{spec.tool_id}.{spec.action}"
        context["tool_schema_digest"] = spec.schema_digest
        # This child proves exactly one registered action. The original user
        # objective remains immutable on the parent; it is not this child's
        # completion criterion (a read may precede a requested business write).
        action_message = f"执行已登记能力 {spec.tool_id}.{spec.action}"
        self.store.check_current(binding.run_id, generation=binding.metadata["generation"])
        if safe_read:
            from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

            plan = PlanGraph(
                plan_id=f"plan_{call['child_task_id']}",
                intent=f"{spec.tool_id}.{spec.action}",
                nodes=[
                    WorkflowNode(
                        node_id="action",
                        tool_id=spec.tool_id,
                        action=spec.action,
                        params=copy.deepcopy(params),
                        risk=spec.risk,
                        idempotent=spec.idempotent,
                    )
                ],
                risk_level=spec.risk,
                metadata={"source": "xiaox_read_task"},
            )
            child = self.orchestrator.start_run_from_plan(
                user_id=binding.run.user_id,
                message=action_message,
                plan=plan,
                runtime_context=context,
                auto_execute=False,
            )
        else:
            child = create_unified_task(
                orchestrator=self.orchestrator,
                user_id=binding.run.user_id,
                task_id=call["child_task_id"],
                title=f"{spec.tool_id}.{spec.action}",
                message=binding.run.message,
                tool_id=spec.tool_id,
                action=spec.action,
                params=copy.deepcopy(params),
                runtime_context=context,
                approval_preview=approval_preview,
            ).run
        # The child id is durable before dispatch. A lost response can only read
        # this task; it cannot mint a new approved operation and execute twice.
        self.store.record_call(binding.run_id, call_id, child_run_id=child.run_id)
        try:
            self.store.check_current(binding.run_id, generation=binding.metadata["generation"])
            self._check_schema(self.authorized_action_spec(binding, args), args)
            self._check_gate(binding, spec, params)
        except XiaoxBindingError:
            self.orchestrator.cancel_run(child.run_id, requested_by=binding.run.user_id)
            raise
        if child.status in {"queued", "running"}:
            # 只读子任务必须派发；自动审批模式下的写子任务也不再停在审批断点。
            try:
                self.orchestrator.execute_dispatched_run(child.run_id)
            except BOUNDARY_ERRORS:
                logger.exception("Xiaox child dispatch failed: %s", child.run_id)
                # Reuse the orchestrator's durable failure transition. A started
                # effect remains blocked for reconciliation; an untouched read
                # can fail without stranding the parent's call reservation.
                self.orchestrator.fail_dispatched_run(child.run_id, open_effects=not safe_read)
                # Settle only the original persisted call before surfacing the
                # original fault to the MCP request boundary. Programming errors
                # must not be translated into an ordinary business failure.
                self._evidence(self.store.get(binding.run_id), call_id)
                raise
        return self._evidence(self.store.get(binding.run_id), call_id)

    @staticmethod
    def _check_schema(spec: ToolActionSpecV2, args: dict[str, Any]) -> None:
        if args.get("schema_digest") != spec.schema_digest:
            raise XiaoxBindingError(
                "schema_changed",
                "请先读取 capability_describe 的当前契约和 schema_digest，再提交动作",
            )

    @staticmethod
    def _child_context(binding: XiaoxBinding, call: dict[str, Any]) -> dict[str, Any]:
        from app.application.agent_orchestrator.budget import AI_COST_BUDGET_KEYS

        context = binding.context
        context.pop("desktop_navigation", None)
        for key in (
            *AI_COST_BUDGET_KEYS,
            "run_id",
            "agent_run_id",
            "task_id",
            "approved_step_id",
            "approval_receipt",
            "idempotency_key",
            "plan_id",
            "node_outputs",
            "_tool_approval_grants",
            "_tool_approval_scope",
            WORKBOOK_WRITE_REVIEW,
            "tool_schema_digest",
        ):
            context.pop(key, None)
        context.pop("attachment_upload_ids", None)
        goal = binding.run.metadata.get("runtime_goal_contract") or {}
        upload_ids = [
            artifact["metadata"]["upload_id"]
            for artifact in goal.get("request", {}).get("attachments", [])
            if artifact.get("source") == "owned_elt_upload"
        ]
        if upload_ids:
            context["attachment_upload_ids"] = upload_ids
        if call.get("budget_units") is not None:
            context["ai_cost_budget_units"] = call["budget_units"]
        context.update(
            task_id=call["child_task_id"],
            parent_run_id=binding.run_id,
            parent_task_id=str(
                (binding.run.metadata.get("task_context") or {}).get("task_id") or binding.run_id
            ),
            root_run_id=str(context.get("root_run_id") or binding.run_id),
            source="xiaox_runtime",
        )
        return context
