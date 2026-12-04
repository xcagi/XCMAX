"""Pure handoff contracts over the existing hierarchy and SQL run.

The host owns phase changes, current authority, transactions and dispatch. These
contracts carry only references and digests, never credentials or receipt bodies.
Their checksum detects corruption; the original SQL guards establish authority.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, NoReturn

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.hierarchy import MAX_NODES, MAX_REVISIONS, HierarchyRevision, NodeId

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Reference = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[^\s\x00-\x1f]+$")]
_REFERENCE = TypeAdapter(Reference)
_NODE_ID = TypeAdapter(NodeId)
_PHASE_FIELDS = frozenset(
    {"state", "reason_code", "created_at", "updated_at", "committed_generation"}
)
_CALL_FIELDS = (
    "fingerprint",
    "tool_id",
    "action",
    "child_task_id",
    "goal_node_id",
    "hierarchy_plan_version",
    "hierarchy_parent_node_id",
    "read_only",
    "isolated_artifact",
    "narrowed_allowed_actions",
    "context_keys",
    "repair_source_node_ids",
)


class MigrationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Migration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    version: Literal[1]
    kind: Literal["plan_revision"]
    state: Literal["prepared", "waiting", "committed", "aborted", "blocked", "completed"]
    migration_id: str = Field(pattern=r"^migration_[a-f0-9]{64}$")
    run_id: Reference
    generation: int = Field(ge=1)
    identity_digest: Digest
    goal_digest: Digest
    source_plan_version: int = Field(ge=0, le=MAX_REVISIONS)
    source_plan_digest: Digest
    target_plan_version: int = Field(ge=1, le=MAX_REVISIONS)
    target_plan_digest: Digest
    proposal: HierarchyRevision
    proposal_digest: Digest
    affected_node_ids: list[NodeId] = Field(max_length=2 * (MAX_NODES + 1))
    inherited_node_ids: list[NodeId] = Field(max_length=MAX_NODES + 1)
    node_mapping: dict[NodeId, NodeId | None] = Field(max_length=MAX_NODES + 1)
    call_identity_digests: dict[Reference, Digest] = Field(max_length=256)
    constraints_digest: Digest
    freeze_unbound: bool
    contract_digest: Digest
    reason_code: str | None = Field(default=None, max_length=256)
    created_at: str | None = Field(default=None, max_length=80)
    updated_at: str | None = Field(default=None, max_length=80)
    committed_generation: int | None = Field(default=None, ge=1)


def _reject(message: str, code: str = "migration_invalid") -> NoReturn:
    raise MigrationError(code, message)


def _digest(value: Any) -> str:
    try:
        return canonical_digest(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise MigrationError("migration_invalid", "迁移合同包含不可持久化的数据") from exc


def _proposal(proposal: dict[str, Any]) -> dict[str, Any]:
    try:
        return HierarchyRevision.model_validate(proposal).model_dump(mode="json")
    except ValidationError as exc:
        raise MigrationError("migration_invalid", "迁移提案不符合原层级计划合同") from exc


def plan_migration_id(run_id: str, proposal: dict[str, Any]) -> str:
    """Stable across retries and grant generations for this original intent."""
    try:
        _REFERENCE.validate_python(run_id, strict=True)
    except ValidationError as exc:
        raise MigrationError("migration_invalid", "迁移必须绑定原任务标识") from exc
    return "migration_" + _digest({"run_id": run_id, "proposal": _proposal(proposal)})


def _plan_nodes(plan: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if plan is None:
        return {}
    if not isinstance(plan, dict) or type(plan.get("version")) is not int:
        _reject("迁移计划缺少有效版本")
    nodes = plan.get("nodes")
    if not isinstance(nodes, dict) or not nodes or len(nodes) > MAX_NODES + 1:
        _reject("迁移计划缺少原节点映射")
    if any(not isinstance(node, dict) or node.get("node_id") != key for key, node in nodes.items()):
        _reject("迁移节点标识与原计划不一致")
    try:
        for key in nodes:
            _NODE_ID.validate_python(key, strict=True)
    except ValidationError as exc:
        raise MigrationError("migration_invalid", "迁移计划节点标识无效") from exc
    return nodes


def _affected(
    previous_plan: dict[str, Any] | None, next_plan: dict[str, Any]
) -> tuple[list[str], list[str], dict[str, str | None]]:
    old, new = _plan_nodes(previous_plan), _plan_nodes(next_plan)
    old_dependencies = (previous_plan or {}).get("execution_dependencies", {})
    new_dependencies = next_plan.get("execution_dependencies", {})
    if not isinstance(old_dependencies, dict) or not isinstance(new_dependencies, dict):
        _reject("迁移计划缺少有效执行依赖")
    nodes = old.keys() | new.keys()
    direct = {key for key in nodes if old.get(key) != new.get(key)}
    affected = direct | {
        key for key in nodes if old_dependencies.get(key, []) != new_dependencies.get(key, [])
    }
    # A changed ancestor can alter the execution envelope of its descendants.
    # Ancestors added later only for aggregate invalidation do not freeze siblings.
    descendants = set(direct)
    for _ in range(MAX_NODES + 1):
        expanded = descendants | {
            key
            for tree in (old, new)
            for key, node in tree.items()
            if node.get("parent_node_id") in descendants
        }
        if expanded == descendants:
            break
        descendants = expanded
    affected |= descendants
    for dependencies in (old_dependencies, new_dependencies):
        if any(
            key not in nodes
            or not isinstance(values, list)
            or any(not isinstance(value, str) or value not in nodes for value in values)
            for key, values in dependencies.items()
        ):
            _reject("迁移计划存在无效依赖引用")
    # Include consumers of changed evidence, including dependencies removed by the
    # new plan. Topology validity remains the existing hierarchy validator's job.
    for _ in range(MAX_NODES + 1):
        expanded = affected | {
            key
            for dependencies in (old_dependencies, new_dependencies)
            for key, values in dependencies.items()
            if affected.intersection(values)
        }
        if expanded == affected:
            break
        affected = expanded
    for _ in range(MAX_NODES + 1):
        expanded = affected | {
            node["parent_node_id"]
            for tree in (old, new)
            for key, node in tree.items()
            if key in affected and node.get("parent_node_id") in nodes
        }
        if expanded == affected:
            break
        affected = expanded
    mapping = {key: key if key in new else None for key in sorted(old)}
    return sorted(affected), sorted((old.keys() & new.keys()) - affected), mapping


def _call_digests(calls: dict[str, dict[str, Any]]) -> dict[str, str]:
    if not isinstance(calls, dict) or len(calls) > 256:
        _reject("迁移原调用记录无效")
    result = {}
    for key, call in calls.items():
        if not isinstance(key, str) or not key or not isinstance(call, dict):
            _reject("迁移原调用身份无效")
        if any(
            not isinstance(call.get(field), str) or not call[field]
            for field in ("fingerprint", "tool_id", "action", "child_task_id")
        ) or not isinstance(call.get("params"), dict):
            _reject("迁移原调用缺少不可变业务身份")
        try:
            for reference in (key, call["child_task_id"], call["tool_id"], call["action"]):
                _REFERENCE.validate_python(reference, strict=True)
            for field in ("goal_node_id", "hierarchy_parent_node_id"):
                reference = call.get(field)
                if reference is not None and reference != "":
                    _NODE_ID.validate_python(reference, strict=True)
        except ValidationError as exc:
            raise MigrationError("migration_invalid", "迁移原调用身份引用无效") from exc
        for flag in ("read_only", "isolated_artifact"):
            if flag in call and type(call[flag]) is not bool:
                _reject("迁移原调用的效果分类无效")
        version = call.get("hierarchy_plan_version")
        if version is not None and (type(version) is not int or version < 1):
            _reject("迁移原调用的计划版本无效")
        # child_run_id may be attached after an already durable claim. Its
        # binding is checked by the existing receipt path, not treated as a new
        # operation here. Receipt, state and cost settlement may change as well.
        result[key] = _digest(
            {
                "call_id": key,
                **{field: call.get(field) for field in _CALL_FIELDS},
                "params_digest": _digest(call["params"]),
            }
        )
    return result


def prepare_plan_migration(
    *,
    run_id: str,
    proposal: dict[str, Any],
    previous_plan: dict[str, Any] | None,
    next_plan: dict[str, Any],
    generation: int,
    calls: dict[str, dict[str, Any]],
    identity_digest: str,
    goal_digest: str,
    constraints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Describe an already validated revision; neither save nor activate it."""
    normalized = _proposal(proposal)
    _plan_nodes(previous_plan)
    _plan_nodes(next_plan)
    source_version = 0 if previous_plan is None else previous_plan["version"]
    if (
        normalized["expected_version"] != source_version
        or next_plan["version"] != source_version + 1
    ):
        _reject("迁移依据的计划版本已变化", "migration_version_conflict")
    for plan in (previous_plan, next_plan):
        if plan is not None and (
            plan.get("owner_run_id", run_id) != run_id
            or plan.get("goal_contract_digest", goal_digest) != goal_digest
        ):
            _reject("迁移计划的原任务或目标绑定不一致")
    if constraints is not None and not isinstance(constraints, dict):
        _reject("迁移约束必须来自原任务状态")
    affected, inherited, mapping = _affected(previous_plan, next_plan)
    entry = {
        "version": 1,
        "kind": "plan_revision",
        "state": "prepared",
        "migration_id": plan_migration_id(run_id, normalized),
        "run_id": run_id,
        "generation": generation,
        "identity_digest": identity_digest,
        "goal_digest": goal_digest,
        "source_plan_version": source_version,
        "source_plan_digest": _digest(previous_plan),
        "target_plan_version": next_plan["version"],
        "target_plan_digest": _digest(next_plan),
        "proposal": normalized,
        "proposal_digest": _digest(normalized),
        "affected_node_ids": affected,
        "inherited_node_ids": inherited,
        "node_mapping": mapping,
        "call_identity_digests": _call_digests(calls),
        "constraints_digest": _digest({} if constraints is None else constraints),
        "freeze_unbound": previous_plan is None,
    }
    entry["contract_digest"] = _digest(
        {key: value for key, value in entry.items() if key not in _PHASE_FIELDS}
    )
    validate_plan_migration(entry)
    return entry


def validate_plan_migration(entry: dict[str, Any]) -> None:
    """Validate stored structure and immutable bindings, not current authority."""
    if not isinstance(entry, dict) or type(entry.get("version")) is not int:
        _reject("迁移协议版本无效")
    try:
        parsed = _Migration.model_validate(entry)
    except ValidationError as exc:
        raise MigrationError("migration_invalid", "迁移合同字段无效或已损坏") from exc
    proposal = parsed.proposal.model_dump(mode="json")
    if (
        entry["proposal"] != proposal
        or parsed.proposal_digest != _digest(proposal)
        or parsed.migration_id != plan_migration_id(parsed.run_id, proposal)
        or parsed.source_plan_version != parsed.proposal.expected_version
        or parsed.target_plan_version != parsed.source_plan_version + 1
        or parsed.freeze_unbound != (parsed.source_plan_version == 0)
        or (parsed.freeze_unbound and parsed.source_plan_digest != _digest(None))
    ):
        _reject("迁移提案与原身份或计划版本不一致")
    if parsed.affected_node_ids != sorted(
        set(parsed.affected_node_ids)
    ) or parsed.inherited_node_ids != sorted(set(parsed.inherited_node_ids)):
        _reject("迁移节点集合必须唯一且规范化")
    if (
        any(target not in (None, source) for source, target in parsed.node_mapping.items())
        or any(
            parsed.node_mapping.get(key) != key or key in parsed.affected_node_ids
            for key in parsed.inherited_node_ids
        )
        or (parsed.freeze_unbound and (parsed.node_mapping or parsed.inherited_node_ids))
    ):
        _reject("迁移成果继承映射无效")
    for name in ("created_at", "updated_at"):
        if name in entry:
            try:
                stamp = datetime.fromisoformat(entry[name])
                if stamp.tzinfo is None:
                    _reject("迁移时间必须包含时区")
            except (TypeError, ValueError) as exc:
                raise MigrationError("migration_invalid", "迁移时间字段无效") from exc
    if "reason_code" in entry and type(entry["reason_code"]) is not str:
        _reject("迁移原因字段无效")
    if "committed_generation" in entry and type(entry["committed_generation"]) is not int:
        _reject("迁移提交代次无效")
    immutable = {
        key: value for key, value in entry.items() if key not in _PHASE_FIELDS | {"contract_digest"}
    }
    if parsed.contract_digest != _digest(immutable):
        _reject("迁移不可变合同摘要不匹配")


def assert_dispatch_unfrozen(migrations: dict[str, dict[str, Any]], goal_node_id: str) -> None:
    """Guard a new operation; callers first return any original call or receipt."""
    if (
        not isinstance(migrations, dict)
        or len(migrations) > MAX_REVISIONS
        or not isinstance(goal_node_id, str)
    ):
        _reject("迁移派发状态无效")
    for key, entry in migrations.items():
        validate_plan_migration(entry)
        if key != entry["migration_id"]:
            _reject("迁移记录标识与原合同不一致")
        if entry["state"] in {"prepared", "waiting"} and (
            goal_node_id in entry["affected_node_ids"]
            or (not goal_node_id and entry["freeze_unbound"])
        ):
            _reject("受影响目标正在交接，请先恢复原迁移或读取原回执", "migration_in_progress")


def no_effect_repair_sources(rows: list[dict[str, Any]]) -> set[str]:
    """Keep original rejected evidence without counting its proved absent effect.

    The host persists repair lineage after plan and SQL receipt validation.
    Generic failure flags alone never exempt a duplicate business operation.
    """
    from app.domain.task_lifecycle.results import execution_result_proven_not_executed

    sources: set[str] = set()
    for row in rows:
        receipt = row.get("receipt") or {}
        if not isinstance(receipt, dict):
            continue
        node, version = row.get("goal_node_id"), row.get("hierarchy_plan_version")
        child, task = row.get("child_run_id"), row.get("child_task_id")
        if (
            not isinstance(child, str)
            or not child
            or any(not isinstance(value, str) or not value for value in (node, task))
            or type(version) is not int
            or version < 1
            or row.get("state") != "failed"
            or receipt.get("status") != "failed"
            or receipt.get("success") is not False
            or receipt.get("verified") is True
            or receipt.get("definitive_failure") is not True
            or receipt.get("artifacts")
            or receipt.get("run_id") != child
            or receipt.get("task_id") != task
            or not execution_result_proven_not_executed(receipt)
        ):
            continue
        if any(
            isinstance(target.get("repair_source_node_ids"), list)
            and node in target["repair_source_node_ids"]
            and target.get("goal_node_id") not in (None, "", node)
            and target.get("child_run_id") not in (None, "", child)
            and type(target.get("hierarchy_plan_version")) is int
            and target["hierarchy_plan_version"] > version
            for target in rows
        ):
            sources.add(child)
    return sources
