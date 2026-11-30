"""Bounded dependency contracts for the existing PlanGraph and SQL execution lane.

The model proposes predicates; this module only evaluates host observations.
Evidence must be constructed by a trusted ledger adapter, never deserialized from
model output. Unknown observations remain unknown under negation. graphlib and
the pinned jsonschema implementation supply graph and data validation.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

if TYPE_CHECKING:
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

_TERMINAL = frozenset({"completed", "failed", "cancelled", "rejected", "skipped"})
_KINDS = frozenset({"status", "data", "artifact", "approval", "verification", "event", "resource"})
_JOINS = frozenset({"all_success", "any_success", "all_done", "quorum"})
_AUTHORITY_FIELDS = frozenset(
    {"user_id", "tenant_id", "task_id", "run_id", "parent_task_id", "parent_run_id", "mod_id"}
)
_MISSING = object()


@dataclass(frozen=True)
class DependencyScope:
    user_id: str
    tenant_id: str
    task_id: str
    mod_id: str = ""
    parent_task_id: str = ""


@dataclass(frozen=True)
class DependencyEvidence:
    """An observation re-read and authorized by the host, with its original receipt."""

    kind: str
    key: str
    scope: DependencyScope
    receipt_id: str
    source: str = ""
    version: str = ""
    state: str = "satisfied"


@dataclass(frozen=True)
class DependencyVerdict:
    state: str
    reasons: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.state == "ready"


class DependencyBindingError(ValueError):
    pass


def dependency_evidence_key(kind: str, source: str, key: str) -> str:
    # JSON encoding avoids collisions when a real business key contains ':'.
    return json.dumps([kind, source, key], ensure_ascii=False, separators=(",", ":"))


def branch_condition_matches(condition: dict[str, Any], output: dict[str, Any]) -> bool:
    """Evaluate the existing routing condition, preserving its wire semantics.

    Routing conditions predate the dependency AST. Missing keys still compare as
    ``None`` and ``equals`` takes precedence over ``value``, including when null.
    Callers must first establish that the source has an original completed result.
    """
    if not isinstance(condition, dict):
        return False
    key = condition.get("key")
    if key is None or not isinstance(key, str):
        return False
    expected = condition.get("equals", condition.get("value"))
    return output.get(key) == expected


def evaluate_branch(node: WorkflowNode, output: dict[str, Any]) -> str | None:
    """Return the first matching branch target, as the existing runtime does."""
    if not isinstance(output, dict):
        output = {}
    for branch in node.branches or []:
        if branch_condition_matches(branch.condition, output):
            return str(branch.target)
    return None


def resolve_successor(node: WorkflowNode, output: dict[str, Any]) -> str | None:
    """Resolve ordered branches, then the optional default routing successor."""
    target = evaluate_branch(node, output)
    if target is not None:
        return target
    return str(node.next) if node.next is not None else None


def control_predecessors(plan: PlanGraph, node: WorkflowNode) -> list[WorkflowNode]:
    return [
        source
        for source in plan.nodes
        if node.node_id in {source.next, *(branch.target for branch in source.branches)}
    ]


def evaluate_control_dependencies(
    plan: PlanGraph,
    node: WorkflowNode,
    statuses: Mapping[str, str],
    outputs: Mapping[str, Any],
) -> DependencyVerdict | None:
    """Judge routing for an unstarted node, using original completed outputs.

    ``None`` means control permits the ordinary dependency evaluator to decide.
    Callers propagate a returned skip only to unstarted nodes, never to calls
    already dispatched or to a business completion receipt.
    """
    incoming = control_predecessors(plan, node)
    sources = tuple(sorted({source.node_id for source in incoming} | set(node.depends_on)))
    if any(
        statuses.get(source.node_id) not in {"completed", "failed", "cancelled", "skipped"}
        for source in incoming
    ):
        return DependencyVerdict("waiting", ("等待条件分支的原始结果",), sources)
    if any(
        statuses.get(source.node_id) == "completed"
        and not isinstance(outputs.get(source.node_id), dict)
        for source in incoming
    ):
        return DependencyVerdict("invalid", ("条件路由缺少原始结果",), sources)
    selected = any(
        statuses.get(source.node_id) == "completed"
        and resolve_successor(source, outputs[source.node_id]) == node.node_id
        for source in incoming
    )
    unselected = (
        incoming
        and not selected
        and all(statuses.get(source.node_id) in {"completed", "skipped"} for source in incoming)
    )
    skip_dependency = node.join == "all_success" and any(
        statuses.get(source) == "skipped" for source in node.depends_on
    )
    if unselected or skip_dependency:
        return DependencyVerdict("skipped", ("未选择分支或其必要前置任务已跳过",), sources)
    if incoming and not selected:
        return DependencyVerdict("blocked", ("上游分支失败或取消，未获得选路证据",), sources)
    return None


def _status(value: Any) -> str:
    value = str(value or "unknown")
    return "completed" if value in {"succeeded", "success"} else value


def _path_parts(path: Any) -> list[str]:
    if not isinstance(path, str) or not path or len(path) > 512:
        raise DependencyBindingError("依赖字段路径为空或超出限制")
    if path.startswith("/"):
        parts = path[1:].split("/")
        if any("~" in part.replace("~0", "").replace("~1", "") for part in parts):
            raise DependencyBindingError("依赖 JSON Pointer 转义无效")
        parts = [part.replace("~1", "/").replace("~0", "~") for part in parts]
    else:
        parts = path.split(".")
    if len(parts) > 32 or any(not part for part in parts):
        raise DependencyBindingError("依赖字段路径无效或过深")
    return parts


def _read_path(value: Any, path: str) -> Any:
    for part in _path_parts(path):
        if isinstance(value, dict):
            value = value.get(part, _MISSING)
        elif isinstance(value, list) and part.isascii() and part.isdecimal():
            index = int(part)
            value = value[index] if index < len(value) else _MISSING
        else:
            return _MISSING
        if value is _MISSING:
            return _MISSING
    return value


def _schema_error(schema: Any) -> str | None:
    if not isinstance(schema, dict) or not schema:
        return "输入绑定必须声明非空 JSON Schema"
    try:
        if len(json.dumps(schema, allow_nan=False)) > 16_384:
            return "依赖数据合同超过大小限制"
        pending = [(schema, 0)]
        while pending:
            value, depth = pending.pop()
            if depth > 16:
                return "依赖数据合同超过嵌套限制"
            if isinstance(value, dict):
                if "$ref" in value or "$dynamicRef" in value:
                    return "依赖数据合同不允许引用外部或递归 Schema"
                if any(key in value for key in ("pattern", "patternProperties", "format")):
                    return "依赖数据合同不允许正则或外部格式校验"
                for key in (
                    "properties",
                    "$defs",
                    "definitions",
                    "dependentSchemas",
                    "dependencies",
                ):
                    children = value.get(key)
                    if isinstance(children, dict):
                        pending.extend((item, depth + 1) for item in children.values())
                for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
                    children = value.get(key)
                    if isinstance(children, list):
                        pending.extend((item, depth + 1) for item in children)
                for key in (
                    "items",
                    "additionalItems",
                    "unevaluatedItems",
                    "additionalProperties",
                    "unevaluatedProperties",
                    "propertyNames",
                    "contains",
                    "not",
                    "if",
                    "then",
                    "else",
                    "contentSchema",
                ):
                    if key in value:
                        pending.append((value[key], depth + 1))
            elif isinstance(value, list):
                pending.extend((item, depth + 1) for item in value)
        Draft202012Validator.check_schema(schema)
    except (SchemaError, TypeError, ValueError, RecursionError):
        return "依赖 JSON Schema 无效"
    return None


def _schema_matches(schema: dict[str, Any], value: Any) -> bool:
    try:
        # The empty registry has no remote retrieval callback, even if a future
        # JSON Schema keyword introduces another nested-schema location.
        return bool(Draft202012Validator(schema, registry=Registry()).is_valid(value))
    except Unresolvable:
        return False


def _condition_error(condition: Any, *, node_id: str) -> str | None:
    if condition == {}:
        return None
    pending = [(condition, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if count > 128 or depth > 16 or not isinstance(item, dict) or not item:
            return "依赖条件格式无效或超过 128 项/16 层限制"
        operator = next((name for name in ("all", "any", "not", "at_least") if name in item), None)
        if operator:
            if set(item) != {operator}:
                return "依赖布尔表达式不能混合运算符或额外字段"
            children = item[operator]
            if operator == "not":
                children = [children]
            elif operator == "at_least":
                if not isinstance(children, dict) or set(children) != {"count", "of"}:
                    return "依赖阈值必须包含 count 和 of"
                threshold, children = children["count"], children["of"]
                if (
                    type(threshold) is not int
                    or not isinstance(children, list)
                    or not 1 <= threshold <= len(children)
                ):
                    return "依赖数量阈值无效"
            if not isinstance(children, list) or not children:
                return "依赖布尔表达式必须包含非空条件列表"
            pending.extend((child, depth + 1) for child in children)
            continue
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in _KINDS:
            return "依赖类型无效"
        allowed = {"kind", "source"}
        if kind == "status":
            allowed.add("is")
            if (
                not isinstance(item.get("is", "completed"), str)
                or item.get("is", "completed") not in _TERMINAL
            ):
                return "状态依赖只能匹配明确终态"
        elif kind == "data":
            allowed.update({"path", "equals", "schema", "version"})
            try:
                _path_parts(item.get("path"))
            except DependencyBindingError as exc:
                return str(exc)
            if "schema" in item and (error := _schema_error(item["schema"])):
                return error
        else:
            allowed.update({"key", "version"})
            if not isinstance(item.get("key"), str) or not item["key"] or len(item["key"]) > 512:
                return "证据依赖必须指定有效 key"
            if (
                kind == "resource"
                and item["key"].startswith("admission:")
                and (item["key"] != f"admission:{node_id}" or item.get("source"))
            ):
                return "资源准入条件只能引用当前节点，且不允许另设来源节点"
        if set(item) - allowed:
            return "依赖条件含未定义字段"
        if kind in {"status", "data", "artifact"} and not item.get("source"):
            return "状态、数据与产物依赖必须指定来源节点"
        if "source" in item and (not isinstance(item["source"], str) or not item["source"]):
            return "依赖来源节点无效"
        if "version" in item and (not isinstance(item["version"], str) or not item["version"]):
            return "依赖来源版本无效"
        try:
            if len(json.dumps(item, allow_nan=False)) > 16_384:
                return "依赖条件超过大小限制"
        except (TypeError, ValueError):
            return "依赖条件必须是有限 JSON 数据"
    return None


def node_dependency_sources(node: WorkflowNode) -> set[str]:
    """Possible predecessor identities, for validation/impact analysis, not AND gating."""
    sources = set(node.depends_on)
    pending: list[Any] = [node.condition]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            source = value.get("source")
            if isinstance(source, str) and source:
                sources.add(source)
            for key in ("all", "any", "not"):
                if key in value:
                    pending.append(value[key])
            threshold = value.get("at_least")
            if isinstance(threshold, dict):
                pending.append(threshold.get("of"))
        elif isinstance(value, list):
            pending.extend(value)
    sources.update(binding["source"] for binding in node.input_bindings.values())
    return sources


def validate_dependency_contracts(plan: PlanGraph) -> str | None:
    if type(plan.protocol_version) is not int or plan.protocol_version not in {1, 2}:
        return "不支持的依赖协议版本"
    if type(plan.revision) is not int or plan.revision < 1:
        return "任务图版本必须为正整数"
    if plan.previous_revision is not None and (
        type(plan.previous_revision) is not int
        or plan.previous_revision != plan.revision - 1
        or plan.revision <= 1
    ):
        return "任务图前序版本无效"
    if plan.protocol_version == 1 and (plan.revision != 1 or plan.previous_revision is not None):
        return "任务图版本变更必须使用协议版本 2"
    if any(not isinstance(node.node_id, str) or not node.node_id for node in plan.nodes):
        return "节点身份必须为非空字符串"
    node_ids = {node.node_id for node in plan.nodes}
    containment: dict[str, set[str]] = {}
    for node in plan.nodes:
        prefix = f"节点 {node.node_id}："
        if not isinstance(node.depends_on, list) or any(
            not isinstance(item, str) or not item for item in node.depends_on
        ):
            return prefix + "依赖身份无效"
        if len(set(node.depends_on)) != len(node.depends_on):
            return prefix + "依赖身份不能重复"
        if (
            not isinstance(node.join, str)
            or node.join not in _JOINS
            or type(node.join_threshold) is not int
        ):
            return prefix + "汇聚规则无效"
        if node.join == "quorum" and not 1 <= node.join_threshold <= len(node.depends_on):
            return prefix + "汇聚数量阈值无效"
        if node.join != "quorum" and node.join_threshold != 1:
            return prefix + "仅 quorum 汇聚允许设置数量阈值"
        if error := _condition_error(node.condition, node_id=node.node_id):
            return prefix + error
        if not isinstance(node.parent_node_id, str) or (
            node.parent_node_id
            and (node.parent_node_id not in node_ids or node.parent_node_id == node.node_id)
        ):
            return prefix + "包含关系引用无效"
        containment[node.node_id] = {node.parent_node_id} if node.parent_node_id else set()
        if not isinstance(node.input_bindings, dict) or len(node.input_bindings) > 128:
            return prefix + "输入绑定格式无效或过多"
        for target, binding in node.input_bindings.items():
            if (
                not isinstance(target, str)
                or not target
                or target.startswith("_")
                or target in _AUTHORITY_FIELDS
            ):
                return prefix + "输入绑定不能改变任务授权或身份字段"
            if (
                not isinstance(binding, dict)
                or set(binding) - {"source", "path", "schema", "version"}
                or not isinstance(binding.get("source"), str)
                or not binding.get("source")
            ):
                return prefix + "输入绑定来源无效"
            try:
                _path_parts(binding.get("path"))
            except DependencyBindingError as exc:
                return prefix + str(exc)
            if error := _schema_error(binding.get("schema")):
                return prefix + error
            if "version" in binding and (
                not isinstance(binding["version"], str) or not binding["version"]
            ):
                return prefix + "输入绑定版本无效"
        if plan.protocol_version == 1 and any(
            (node.condition, node.input_bindings, node.parent_node_id, node.join != "all_success")
        ):
            return prefix + "扩展依赖必须使用协议版本 2"
    try:
        TopologicalSorter(containment).prepare()
    except CycleError:
        return "任务包含关系形成环"
    return None


def _contains_reference_template(value: Any) -> bool:
    if isinstance(value, str):
        return "{{" in value
    if isinstance(value, Mapping):
        return any(_contains_reference_template(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_reference_template(item) for item in value)
    return False


def bind_inputs(
    node: WorkflowNode,
    outputs: Mapping[str, Any],
    *,
    output_versions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Copy only declared, typed upstream fields into tool parameters; never mutate facts."""
    params = copy.deepcopy(node.params)
    for target, binding in node.input_bindings.items():
        if (
            not isinstance(target, str)
            or not target
            or target.startswith("_")
            or target in _AUTHORITY_FIELDS
        ):
            raise DependencyBindingError("输入绑定不能改变任务授权或身份字段")
        source = binding["source"]
        if source not in outputs:
            raise DependencyBindingError(f"输入 {target} 缺少上游 {source} 的已验证结果")
        if binding.get("version") and (output_versions or {}).get(source) != binding["version"]:
            raise DependencyBindingError(f"输入 {target} 的来源版本不匹配")
        value = _read_path(outputs[source], binding["path"])
        if value is _MISSING:
            raise DependencyBindingError(f"输入 {target} 缺少来源字段 {binding['path']}")
        if _schema_error(binding["schema"]) or not _schema_matches(binding["schema"], value):
            raise DependencyBindingError(f"输入 {target} 不符合数据类型合同")
        # Existing downstream execution boundaries still recognize template syntax.
        # Until they can transport it literally, refuse it before any legacy resolver
        # can reinterpret an upstream data field as a different source reference.
        if _contains_reference_template(value):
            raise DependencyBindingError(
                f"输入 {target} 含模板形状数据，当前执行链不能安全保留字面值"
            )
        params[target] = copy.deepcopy(value)
    return params


def _combine(values: list[tuple[str, str]], count: int) -> tuple[str, str]:
    reasons = "; ".join(reason for _, reason in values if reason)
    if any(state == "invalid" for state, _ in values):
        return "invalid", reasons
    true = sum(state == "true" for state, _ in values)
    possible = sum(state != "false" for state, _ in values)
    if true >= count:
        return "true", reasons
    if possible < count:
        return "false", reasons
    return ("unknown" if any(state == "unknown" for state, _ in values) else "waiting"), reasons


def _condition_value(
    condition: dict[str, Any],
    statuses: Mapping[str, str],
    outputs: Mapping[str, Any],
    evidence: Mapping[str, DependencyEvidence],
    scope: DependencyScope | None,
    versions: Mapping[str, str],
) -> tuple[str, str]:
    if not condition:
        return "true", ""
    for operator in ("all", "any", "at_least", "not"):
        if operator not in condition:
            continue
        children = condition[operator]
        if operator == "not":
            state, reason = _condition_value(children, statuses, outputs, evidence, scope, versions)
            return {"true": "false", "false": "true"}.get(state, state), reason
        count = 1 if operator == "any" else len(children)
        if operator == "at_least":
            count, children = children["count"], children["of"]
        return _combine(
            [
                _condition_value(child, statuses, outputs, evidence, scope, versions)
                for child in children
            ],
            count,
        )
    kind, source = condition["kind"], condition.get("source", "")
    status = _status(statuses.get(source))
    if kind in {"status", "data"}:
        if status not in _TERMINAL:
            return ("unknown" if status == "unknown" else "waiting"), f"{source}: {status}"
        if kind == "status":
            return (
                "true" if status == condition.get("is", "completed") else "false"
            ), f"{source}: {status}"
        if status != "completed":
            return "false", f"{source}: {status}"
        if source not in outputs:
            return "unknown", f"{source}: 缺少已验证结果"
        if condition.get("version") and versions.get(source) != condition["version"]:
            return "invalid", f"{source}: 结果版本不匹配"
        value = _read_path(outputs[source], condition["path"])
        if value is _MISSING:
            return "invalid", f"{source}: 缺少字段 {condition['path']}"
        if "schema" in condition and not _schema_matches(condition["schema"], value):
            return "invalid", f"{source}: 数据类型不符合合同"
        # JSON equality must not confuse booleans with numeric 0/1.
        try:
            matched = "equals" not in condition or json.dumps(
                value, sort_keys=True, allow_nan=False
            ) == json.dumps(condition["equals"], sort_keys=True, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            return "invalid", f"{source}: 数据结果不是有限 JSON 值"
        return (
            "true" if matched else "false"
        ), f"{source}: 数据条件{'满足' if matched else '不满足'}"
    key = condition["key"]
    record = evidence.get(dependency_evidence_key(kind, source, key))
    if record is None:
        return "unknown", f"{kind}:{key}: 等待原始业务证据"
    if (
        not isinstance(record, DependencyEvidence)
        or not isinstance(scope, DependencyScope)
        or not all((scope.user_id, scope.tenant_id, scope.task_id))
        or record.scope != scope
        or (record.kind, record.source, record.key) != (kind, source, key)
        or not record.receipt_id
    ):
        return "invalid", f"{kind}:{key}: 证据身份或租户作用域无效"
    if condition.get("version") and record.version != condition["version"]:
        return "invalid", f"{kind}:{key}: 证据版本不匹配"
    state = {
        "satisfied": "true",
        "failed": "false",
        "waiting": "waiting",
        "unknown": "unknown",
        "invalid": "invalid",
    }.get(record.state, "invalid")
    return state, f"{kind}:{key}: {record.state} [{record.receipt_id}]"


def evaluate_node_dependencies(
    plan: PlanGraph,
    node: WorkflowNode,
    statuses: Mapping[str, str],
    outputs: Mapping[str, Any],
    evidence: Mapping[str, DependencyEvidence] | None = None,
    *,
    scope: DependencyScope | None = None,
    output_versions: Mapping[str, str] | None = None,
    validate: bool = True,
) -> DependencyVerdict:
    """Determine readiness without dispatching, granting authority, or changing state."""
    if validate:
        from app.application.workflow.workflow_types import validate_plan_graph

        if error := validate_plan_graph(plan):
            return DependencyVerdict("invalid", (error,))
    if not any(candidate is node or candidate == node for candidate in plan.nodes):
        return DependencyVerdict("invalid", ("节点不属于当前任务图",))
    sources = tuple(sorted(node_dependency_sources(node)))
    own_status = _status(statuses.get(node.node_id))
    if own_status in _TERMINAL:
        return DependencyVerdict(
            "skipped", (f"{node.node_id}: 已进入终态 {own_status}，保留原始事实",), sources
        )
    if node.node_id in statuses and own_status in {
        "running",
        "retrying",
        "queued",
        "dispatched",
        "unknown",
    }:
        return DependencyVerdict(
            "waiting", (f"{node.node_id}: {own_status}，等待原执行身份与回执",), sources
        )
    values = []
    for source in node.depends_on:
        status = _status(statuses.get(source))
        if status in _TERMINAL:
            truth = status == "completed" or node.join == "all_done"
            values.append(("true" if truth else "false", f"{source}: {status}"))
        else:
            values.append(("unknown" if status == "unknown" else "waiting", f"{source}: {status}"))
    threshold = (
        node.join_threshold
        if node.join == "quorum"
        else (1 if node.join == "any_success" and values else len(values))
    )
    joined = _combine(values, threshold)
    condition = _condition_value(
        node.condition, statuses, outputs, evidence or {}, scope, output_versions or {}
    )
    bindings = []
    for binding in node.input_bindings.values():
        source = binding["source"]
        status = _status(statuses.get(source))
        bindings.append(
            (
                "true"
                if status == "completed"
                else ("false" if status in _TERMINAL else "unknown"),
                f"输入来源 {source}: {status}",
            )
        )
    state, reason = _combine([joined, condition, *bindings], 2 + len(bindings))
    if state == "true":
        try:
            bind_inputs(node, outputs, output_versions=output_versions)
        except DependencyBindingError as exc:
            return DependencyVerdict("invalid", (str(exc),), sources)
    mapped = {
        "true": "ready",
        "false": "blocked",
        "unknown": "waiting",
        "waiting": "waiting",
        "invalid": "invalid",
    }[state]
    return DependencyVerdict(mapped, tuple(reason.split("; ")) if reason else (), sources)
