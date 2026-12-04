"""Frozen child-task boundaries; validation never grants execution authority.

Pydantic defines the wire protocol; jsonschema checks the original payloads.
The existing AgentRun metadata stores these values, not a second task ledger.
"""

from __future__ import annotations

import copy
import json
import math
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Any, Literal, Self

from jsonschema import Draft202012Validator, FormatChecker, SchemaError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from referencing import Registry, Resource
from referencing.exceptions import CannotDetermineSpecification, Unresolvable
from referencing.jsonschema import DRAFT202012

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

SUBTASK_PROTOCOL: Literal["xcmax.subtask.v1"] = "xcmax.subtask.v1"
_MAX_JSON_BYTES = 1_048_576
_MAX_JSON_DEPTH = 32
_MAX_JSON_NODES = 16_384
_MISSING = object()
Identity = Annotated[str, Field(min_length=1, max_length=160)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Boundary = Annotated[str, Field(min_length=1, max_length=4000)]
Action = Annotated[str, Field(min_length=3, max_length=240, pattern=r"^[\w-]+\.[\w.:-]+$")]


class SubtaskContractError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _bounded_json(value: Any) -> None:
    """Check shape before recursive libraries, including cycles and nonfinite numbers."""
    pending = [(value, 0)]
    count = 0
    text_bytes = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if count > _MAX_JSON_NODES or depth > _MAX_JSON_DEPTH:
            raise SubtaskContractError("contract_json_limit", "合同 JSON 层级或节点数超限")
        if isinstance(item, dict):
            if len(item) > _MAX_JSON_NODES:
                raise SubtaskContractError("contract_json_limit", "合同 JSON 节点数超限")
            if any(type(key) is not str for key in item):
                raise SubtaskContractError("contract_json_invalid", "合同 JSON 的键必须是字符串")
            pending.extend((key, depth + 1) for key in item)
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            if len(item) > _MAX_JSON_NODES:
                raise SubtaskContractError("contract_json_limit", "合同 JSON 节点数超限")
            pending.extend((child, depth + 1) for child in item)
        elif type(item) is str:
            if len(item) > _MAX_JSON_BYTES:
                raise SubtaskContractError("contract_json_limit", "合同 JSON 字节数超限")
            try:
                text_bytes += len(item.encode("utf-8"))
            except UnicodeError as exc:
                raise SubtaskContractError("contract_json_invalid", "合同含无效 Unicode") from exc
            if text_bytes > _MAX_JSON_BYTES:
                raise SubtaskContractError("contract_json_limit", "合同 JSON 字节数超限")
        elif type(item) is float:
            if not math.isfinite(item):
                raise SubtaskContractError("contract_json_invalid", "合同不能包含非有限数值")
        elif item is not None and type(item) not in (bool, int):
            raise SubtaskContractError("contract_json_invalid", "合同必须使用 JSON 原生类型")
    try:
        size = len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise SubtaskContractError("contract_json_invalid", "合同 JSON 无法持久化") from exc
    if size > _MAX_JSON_BYTES:
        raise SubtaskContractError("contract_json_limit", "合同 JSON 字节数超限")


def _schema(schema: dict[str, Any]) -> Draft202012Validator:
    _bounded_json(schema)
    try:
        Draft202012Validator.check_schema(schema)
        resource = Resource.from_contents(schema, default_specification=DRAFT202012)
        root = resource.id() or "urn:xcmax:subtask-schema"
        registry = Registry().with_resource(root, resource).crawl()
        pending = [(resource, registry.resolver(root))]
        while pending:
            current, resolver = pending.pop()
            contents = current.contents
            if isinstance(contents, dict):
                if contents.get("$schema") not in {
                    None,
                    "https://json-schema.org/draft/2020-12/schema",
                    "http://json-schema.org/draft/2020-12/schema",
                }:
                    raise SubtaskContractError(
                        "contract_schema_invalid", "合同须使用 JSON Schema 2020-12"
                    )
                for key in ("$ref", "$dynamicRef"):
                    if key not in contents:
                        continue
                    if not isinstance(contents[key], str) or not contents[key].startswith("#"):
                        raise SubtaskContractError(
                            "contract_schema_external_ref", "合同禁止外部 Schema 引用"
                        )
                    resolver.lookup(contents[key])
                target, cursor, seen = contents, resolver, set()
                while isinstance(target, dict) and "$ref" in target:
                    if id(target) in seen:
                        raise SubtaskContractError(
                            "contract_schema_invalid", "Schema 引用无条件递归"
                        )
                    seen.add(id(target))
                    resolved = cursor.lookup(target["$ref"])
                    target, cursor = resolved.contents, resolved.resolver
            pending.extend(
                (child, resolver.in_subresource(child)) for child in current.subresources()
            )
        return Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())
    except (SchemaError, Unresolvable, CannotDetermineSpecification, RecursionError) as exc:
        raise SubtaskContractError("contract_schema_invalid", "合同 Schema 无效") from exc


def _validate_data(schema: dict[str, Any], data: Any, subject: str) -> None:
    _bounded_json(data)
    validator = _schema(schema)
    try:
        if next(validator.iter_errors(data), None) is not None:
            raise SubtaskContractError(
                f"contract_{subject}_invalid", f"子任务{subject}不符合冻结 Schema"
            )
    except (Unresolvable, RecursionError) as exc:
        raise SubtaskContractError(
            "contract_schema_invalid", "合同 Schema 引用无效或递归超限"
        ) from exc


class _StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )


class EmployeeAssignment(_StrictModel):
    """Model-proposed graph node; local IDs carry no host identity or permission."""

    task_id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,95}$")
    employee_id: Identity
    objective: str = Field(min_length=1, max_length=12000)
    depends_on: list[str] = Field(default_factory=list, max_length=256)
    input: dict[str, Any] = Field(default_factory=dict)
    acceptance_conditions: list[Boundary] = Field(default_factory=list, max_length=128)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    in_scope: list[Boundary] = Field(default_factory=list, max_length=128)
    out_of_scope: list[Boundary] = Field(default_factory=list, max_length=128)
    required_capabilities: list[Identity] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def validate_assignment(self) -> Self:
        if not self.employee_id.strip() or not self.objective.strip():
            raise ValueError("assignment must name an employee and an objective")
        if self.employee_id != self.employee_id.strip():
            raise ValueError("employee identity must be exact")
        if self.task_id in self.depends_on or len(self.depends_on) != len(set(self.depends_on)):
            raise ValueError("assignment dependencies must be unique and exclude itself")
        _bounded_json(self.input)
        _schema(self.output_schema)
        if any(
            not item.strip()
            for item in [*self.acceptance_conditions, *self.in_scope, *self.out_of_scope]
        ):
            raise ValueError("assignment boundaries cannot be blank")
        return self


class SubtaskBudget(_StrictModel):
    """None means no declared ceiling, never permission to exceed the parent.

    Tokens/cost are additive allocations. Time/concurrency are per-child limits;
    the existing runtime and shared resource pool enforce actual consumption.
    """

    token_limit: int | None = Field(default=None, ge=0)
    cost_units: int | None = Field(default=None, ge=0)
    time_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    concurrency: int | None = Field(default=None, ge=1)


class SubtaskSource(_StrictModel):
    kind: Literal["file", "database", "receipt", "parent_goal", "host_context"]
    ref: Identity
    digest: Digest
    task_id: Identity | None = None


class SubtaskWorkspace(_StrictModel):
    workspace_id: str = Field(default="", max_length=160)
    path: str = Field(default="", max_length=1024)
    isolation: Literal["task", "worktree", "directory", "business_workspace"] = "task"


class SubtaskContract(_StrictModel):
    protocol: Literal["xcmax.subtask.v1"] = SUBTASK_PROTOCOL
    version: Literal[1] = 1
    revision: int = Field(default=1, ge=1)
    previous_digest: Digest | None = None
    relation: Literal["subtask", "handoff", "continuation"] = "subtask"
    task_id: Identity
    run_id: Identity
    parent_task_id: Identity
    parent_run_id: Identity
    root_run_id: Identity
    owner_id: Identity
    tenant_id: Identity
    mod_id: str = Field(default="", max_length=160)
    employee_id: str = Field(default="", max_length=160)
    objective: str = Field(min_length=1, max_length=65536)
    parent_goal_digest: Digest
    acceptance_conditions: list[Boundary] = Field(min_length=1, max_length=128)
    in_scope: list[Boundary] = Field(default_factory=list, max_length=128)
    out_of_scope: list[Boundary] = Field(default_factory=list, max_length=128)
    forbidden_actions: list[Action] = Field(default_factory=list, max_length=512)
    input_data: Any = Field(default_factory=dict)
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    input_sources: list[SubtaskSource] = Field(default_factory=list, max_length=256)
    output_schema: dict[str, Any]
    delivery_schema: dict[str, Any] = Field(default_factory=dict)
    delivery_kind: Literal["envelope", "json_text", "node_outputs"] = "envelope"
    dependency_task_ids: list[Identity] = Field(default_factory=list, max_length=256)
    required_capabilities: list[Identity] = Field(default_factory=list, max_length=256)
    allowed_actions: list[Action] = Field(default_factory=list, max_length=512)
    workspace: SubtaskWorkspace = Field(default_factory=SubtaskWorkspace)
    budget: SubtaskBudget = Field(default_factory=SubtaskBudget)
    deadline: str | None = None
    cancel_policy: Literal["propagate", "detach"] = "propagate"
    digest: str = ""

    @field_validator("version", mode="before")
    @classmethod
    def integer_version(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("version must be an integer")
        return value

    @field_validator(
        "task_id",
        "run_id",
        "parent_task_id",
        "parent_run_id",
        "root_run_id",
        "owner_id",
        "tenant_id",
    )
    @classmethod
    def exact_identity(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("identity must be nonblank and exact")
        return value

    @field_validator("deadline")
    @classmethod
    def aware_deadline(cls, value: str | None) -> str | None:
        if value is not None:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is None:
                raise ValueError("deadline requires an explicit timezone")
        return value

    @field_validator("objective", "acceptance_conditions", "in_scope", "out_of_scope")
    @classmethod
    def meaningful_text(cls, value):
        values = value if isinstance(value, list) else [value]
        if any(not item.strip() for item in values):
            raise ValueError("contract boundaries cannot be blank")
        return value

    @model_validator(mode="after")
    def coherent_contract(self) -> Self:
        if (
            self.run_id == self.parent_run_id
            or (self.relation == "subtask" and self.task_id == self.parent_task_id)
            or (self.relation == "continuation" and self.task_id != self.parent_task_id)
        ):
            raise ValueError("child identity must differ from its parent")
        if (self.revision == 1) != (self.previous_digest is None):
            raise ValueError("a revision must link its previous frozen digest")
        for values in (self.dependency_task_ids, self.allowed_actions, self.forbidden_actions):
            if len(values) != len(set(values)):
                raise ValueError("contract identity lists must be unique")
        if self.task_id in self.dependency_task_ids:
            raise ValueError("a task cannot depend on itself")
        if set(self.allowed_actions) & set(self.forbidden_actions):
            raise ValueError("an action cannot be both allowed and forbidden")
        _schema(self.input_schema)
        _schema(self.output_schema)
        _schema(self.delivery_schema)
        _validate_data(self.input_schema, self.input_data, "input")
        return self


def _parse(value: Any) -> SubtaskContract:
    if isinstance(value, SubtaskContract):
        legacy_delivery = not {"delivery_schema", "delivery_kind"} & value.model_fields_set
        value = value.model_dump(mode="python")
        if legacy_delivery:
            value.pop("delivery_schema")
            value.pop("delivery_kind")
    _bounded_json(value)
    try:
        return SubtaskContract.model_validate(copy.deepcopy(value))
    except (ValidationError, ValueError) as exc:
        if isinstance(exc, SubtaskContractError):
            raise
        raise SubtaskContractError("contract_invalid", "子任务合同字段或边界无效") from exc


def freeze_contract(payload: Any, *, previous: Any = None) -> dict[str, Any]:
    """Normalize and freeze a host-admitted proposal; this does not authorize it."""
    contract = _parse(payload)
    if previous is None:
        if contract.revision != 1:
            raise SubtaskContractError("contract_revision_missing", "修订必须提供原冻结合同")
    else:
        original = validate_contract(previous)
        identity = (
            "task_id",
            "run_id",
            "parent_task_id",
            "parent_run_id",
            "root_run_id",
            "owner_id",
            "tenant_id",
            "mod_id",
            "relation",
        )
        if (
            contract.revision != original.revision + 1
            or contract.previous_digest != original.digest
            or any(getattr(contract, key) != getattr(original, key) for key in identity)
        ):
            raise SubtaskContractError(
                "contract_revision_invalid", "修订必须保留原任务身份并引用原合同"
            )
    result = contract.model_dump(mode="json", exclude={"digest"})
    return {**result, "digest": canonical_digest(result)}


def validate_contract(value: Any) -> SubtaskContract:
    """Recheck deep mutable payloads and canonical digest on every trust boundary."""
    contract = _parse(value)
    content = contract.model_dump(mode="json", exclude={"digest"})
    if not {"delivery_schema", "delivery_kind"} & contract.model_fields_set:
        # Previously frozen v1 evidence keeps its exact digest. New admission
        # always freezes both delivery fields; this does not migrate old authority.
        content.pop("delivery_schema")
        content.pop("delivery_kind")
    expected = canonical_digest(content)
    if contract.digest != expected:
        raise SubtaskContractError("contract_changed", "冻结子任务合同已改变或缺少摘要")
    return contract


def validate_contract_input(value: Any, data: Any = _MISSING) -> None:
    contract = validate_contract(value)
    _validate_data(
        contract.input_schema, contract.input_data if data is _MISSING else data, "input"
    )


def validate_contract_output(
    value: Any, output: Any, *, output_schema: dict[str, Any] | None = None
) -> None:
    contract = validate_contract(value)
    _validate_data(
        output_schema if output_schema is not None else contract.output_schema, output, "output"
    )
    delivery = output
    if contract.delivery_kind == "json_text":
        result = output.get("xiaox_result") if isinstance(output, dict) else None
        raw = result.get("output") if isinstance(result, dict) else None
        if not isinstance(raw, str):
            raise SubtaskContractError("contract_delivery_invalid", "原子任务缺少 JSON 文本交付")

        def unique_object(pairs):
            parsed = {}
            for key, item in pairs:
                if key in parsed:
                    raise ValueError("duplicate JSON key")
                parsed[key] = item
            return parsed

        try:
            delivery = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, RecursionError) as exc:
            raise SubtaskContractError(
                "contract_delivery_invalid", "原子任务交付不是无歧义 JSON"
            ) from exc
    elif contract.delivery_kind == "node_outputs":
        delivery = output.get("node_outputs") if isinstance(output, dict) else None
        if not isinstance(delivery, dict):
            raise SubtaskContractError("contract_delivery_invalid", "原任务缺少节点交付")
    _validate_data(contract.delivery_schema, delivery, "delivery")


def validate_contract_set(
    values: list[Any],
    *,
    parent_budget: SubtaskBudget | dict[str, Any] | None = None,
    known_dependency_task_ids: set[str] | None = None,
) -> list[SubtaskContract]:
    """Validate one admitted sibling batch; persistence and dispatch remain external."""
    if not isinstance(values, list) or not values or len(values) > 256:
        raise SubtaskContractError("contract_set_invalid", "子任务合同集合须包含 1 至 256 项")
    contracts = [validate_contract(value) for value in values]
    ids = {value.task_id for value in contracts}
    if len(ids) != len(contracts) or len({value.run_id for value in contracts}) != len(contracts):
        raise SubtaskContractError("contract_identity_duplicate", "子任务或运行身份重复")
    sibling = (
        "parent_task_id",
        "parent_run_id",
        "root_run_id",
        "owner_id",
        "tenant_id",
        "mod_id",
        "parent_goal_digest",
    )
    if any(
        any(getattr(value, key) != getattr(contracts[0], key) for key in sibling)
        for value in contracts
    ):
        raise SubtaskContractError(
            "contract_scope_mismatch", "合同集合不属于同一父任务目标及授权范围"
        )
    known = known_dependency_task_ids or set()
    graph = {}
    for value in contracts:
        if set(value.dependency_task_ids) - ids - known:
            raise SubtaskContractError("contract_dependency_missing", "子任务依赖缺失")
        graph[value.task_id] = set(value.dependency_task_ids) & ids
    try:
        tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise SubtaskContractError("contract_dependency_cycle", "子任务依赖存在循环") from exc
    if parent_budget is not None:
        try:
            parent = SubtaskBudget.model_validate(parent_budget)
        except ValidationError as exc:
            raise SubtaskContractError("contract_budget_invalid", "父任务预算无效") from exc
        for field in SubtaskBudget.model_fields:
            ceiling = getattr(parent, field)
            if ceiling is None:
                continue
            allocations = [getattr(value.budget, field) for value in contracts]
            if any(item is None for item in allocations):
                raise SubtaskContractError(
                    "contract_budget_missing", "子任务缺少父任务要求的预算上限"
                )
            declared = [item for item in allocations if item is not None]
            total = sum(declared) if field in {"token_limit", "cost_units"} else max(declared)
            if total > ceiling:
                raise SubtaskContractError("contract_budget_exceeded", "子任务预算超过父任务上限")
    return contracts
