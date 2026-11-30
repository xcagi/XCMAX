"""Untrusted revision DTOs and deterministic guards over the existing PlanGraph.

This module never plans, authorizes, dispatches or persists. Codex proposes a
revision; the existing run transaction owns its acceptance and activation.
"""

from __future__ import annotations

import copy
import re
from collections import deque
from dataclasses import replace
from typing import Any, Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field

from app.application.agent_orchestrator.param_references import validate_plan_references
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.workflow.workflow_types import (
    Branch,
    PlanGraph,
    WorkflowNode,
    step_plan_nodes,
    validate_plan_graph,
)
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.results import (
    execution_result_envelopes,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
)

_REFERENCE = re.compile(
    r"\{\{\s*((?:(?:node_outputs|outputs|steps|nodes)\.)*)([\w\-\u4e00-\u9fff]+)([^{}]*)\}\}"
)


class PlanRevisionError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RevisionBranch(_Contract):
    target: str = Field(min_length=1, max_length=200)
    condition: dict[str, Any] = Field(default_factory=dict)


class RevisionNode(_Contract):
    node_id: str = Field(min_length=1, max_length=200, pattern=r"^[\w\-]+$")
    tool_id: str = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=200)
    params: dict[str, Any] = Field(default_factory=dict)
    risk: Literal["low", "medium", "high"] = "medium"
    idempotent: bool = False
    description: str = Field(default="", max_length=2000)
    depends_on: list[str] = Field(default_factory=list, max_length=128)
    next: str | None = None
    branches: list[RevisionBranch] = Field(default_factory=list, max_length=32)

    def to_node(self) -> WorkflowNode:
        data = self.model_dump(exclude={"branches"})
        return WorkflowNode(**data, branches=[Branch(**row.model_dump()) for row in self.branches])


class ReplacementContract(_Contract):
    # These are coverage claims, not independent acceptance verdicts.
    goal_refs: list[str] = Field(min_length=1, max_length=128)
    acceptance: list[str] = Field(min_length=1, max_length=128)
    output_schema: dict[str, Any]
    reads: list[str] = Field(default_factory=list, max_length=128)
    writes: list[str] = Field(default_factory=list, max_length=128)
    exclusive_resources: list[str] = Field(default_factory=list, max_length=128)
    consistency_group: str = Field(default="", max_length=200)


class PlanRevision(_Contract):
    protocol: Literal["local_plan_revision.v1"] = "local_plan_revision.v1"
    base_version: int = Field(ge=0)
    goal_digest: str = Field(min_length=64, max_length=64)
    reason: str = Field(min_length=1, max_length=4000)
    replacements: dict[str, list[str]]
    output_sources: dict[str, str]
    nodes: list[RevisionNode] = Field(min_length=1, max_length=128)
    contracts: dict[str, ReplacementContract]
    estimated_cost_units: int = Field(default=0, ge=0)
    estimated_duration_ms: int = Field(default=0, ge=0)


class FailureResult(_Contract):
    protocol: Literal["local_failure.v1"] = "local_failure.v1"
    node_id: str
    step_id: str
    kind: Literal["transient", "permanent", "permission", "parameter", "resource", "unknown"]
    strategy: Literal["retry", "repair", "reconcile", "redecompose", "compensate", "wait"]
    outcome: Literal["failed", "partial", "unknown"]
    root_node_ids: list[str]
    completed_node_ids: list[str]
    evidence_call_ids: list[str]
    error_code: str


class FailureImpact(_Contract):
    root_node_ids: list[str]
    affected_node_ids: list[str]
    independent_node_ids: list[str]
    implicit_edges: list[tuple[str, str]]
    unknown_dependencies: bool


def goal_digest(run: AgentRun) -> str:
    if run.metadata.get("runtime_goal_contract") is not None:
        return str(validate_runtime_goal(run))
    return str(build_goal_contract(run)["digest"])


def _contracts(plan: PlanGraph) -> dict[str, dict[str, Any]]:
    value = plan.metadata.get("node_contracts")
    if value is None:
        return {}
    if not isinstance(value, dict) or any(not isinstance(row, dict) for row in value.values()):
        raise PlanRevisionError("invalid_plan_contract", "Original node contracts are invalid")
    return value


def _references(value: Any) -> list[tuple[str, str]]:
    if isinstance(value, dict):
        return [item for child in value.values() for item in _references(child)]
    if isinstance(value, list):
        return [item for child in value for item in _references(child)]
    if not isinstance(value, str):
        return []
    return [(match[2], match[3]) for match in _REFERENCE.finditer(value)]


def _map_references(value: Any, sources: dict[str, str], *, semantic: bool = False) -> Any:
    if isinstance(value, dict):
        return {
            key: _map_references(child, sources, semantic=semantic) for key, child in value.items()
        }
    if isinstance(value, list):
        return [_map_references(child, sources, semantic=semantic) for child in value]
    if isinstance(value, str):
        return _REFERENCE.sub(
            lambda match: (
                "{{"
                + ("" if semantic else match[1])
                + sources.get(match[2], match[2])
                + match[3].strip()
                + "}}"
            ),
            value,
        )
    return copy.deepcopy(value)


def _edges(plan: PlanGraph) -> tuple[dict[str, set[str]], list[tuple[str, str]]]:
    successors: dict[str, set[str]] = {node.node_id: set() for node in plan.nodes}
    implicit: set[tuple[str, str]] = set()
    for node in plan.nodes:
        for source in node.depends_on:
            successors[source].add(node.node_id)
        for source, _path in _references(node.params):
            if source not in successors:
                raise PlanRevisionError("invalid_reference", f"Unknown input source: {source}")
            if node.node_id not in successors[source]:
                implicit.add((source, node.node_id))
                successors[source].add(node.node_id)
    contracts = _contracts(plan)
    for source in successors:
        left = contracts.get(source) or {}
        for target in successors:
            if source == target:
                continue
            right = contracts.get(target) or {}
            same_group = bool(left.get("consistency_group")) and left.get(
                "consistency_group"
            ) == right.get("consistency_group")
            data_dependency = set(left.get("writes") or []) & set(right.get("reads") or [])
            resource_conflict = set(left.get("exclusive_resources") or []) & set(
                right.get("exclusive_resources") or []
            )
            competing_writes = set(left.get("writes") or []) & set(right.get("writes") or [])
            if same_group or data_dependency or resource_conflict or competing_writes:
                implicit.add((source, target))
                successors[source].add(target)
    return successors, sorted(implicit)


def _reachable(edges: dict[str, set[str]], roots: set[str]) -> set[str]:
    seen = set(roots)
    pending = deque(roots)
    while pending:
        for target in edges.get(pending.popleft(), set()) - seen:
            seen.add(target)
            pending.append(target)
    return seen


def _affected_nodes(
    plan: PlanGraph, dependencies: dict[str, set[str]], failures: set[str]
) -> set[str]:
    # Match the existing LangGraph scheduler: required inputs use AND, while
    # alternative routers keep their target available until every source fails.
    routes = {
        node.node_id: {
            target for target in [node.next, *(b.target for b in node.branches)] if target
        }
        for node in plan.nodes
    }
    sources: dict[str, set[str]] = {}
    for source, targets in routes.items():
        for target in targets:
            sources.setdefault(target, set()).add(source)
    affected, pending = set(failures), deque(failures)
    while pending:
        source = pending.popleft()
        dependents = dependencies[source] | {
            target for target in routes[source] if sources[target] <= affected
        }
        for target in dependents - affected:
            affected.add(target)
            pending.append(target)
    return affected


def failure_impact(plan: PlanGraph, failed_ids: list[str] | set[str]) -> FailureImpact:
    if error := validate_plan_graph(plan):
        raise PlanRevisionError("invalid_plan", error)
    failures = set(failed_ids)
    identities = {node.node_id for node in plan.nodes}
    if not failures or not failures <= identities:
        raise PlanRevisionError(
            "unknown_failure_node", "Failure nodes must belong to the active plan"
        )
    edges, implicit = _edges(plan)
    roots = {
        node for node in failures if node not in _affected_nodes(plan, edges, failures - {node})
    } or failures  # A shared consistency group has no unique causal root.
    affected = _affected_nodes(plan, edges, failures)
    return FailureImpact(
        root_node_ids=sorted(roots),
        affected_node_ids=sorted(affected),
        independent_node_ids=sorted(identities - affected),
        implicit_edges=implicit,
        unknown_dependencies=not all(
            (_contracts(plan).get(node) or {}).get("dependency_facts_complete") is True
            for node in identities
        ),
    )


def frozen_verified_results(run: AgentRun) -> list[dict[str, Any]]:
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        verified_effect_receipt,
    )

    result = []
    compensated = set(run.metadata.get("compensated_node_ids") or [])
    for step in run.steps:
        if step.node_id in compensated or not verified_effect_receipt(run, step):
            continue
        call = latest_step_call(run, step)
        assert call is not None  # verified_effect_receipt requires this bound call.
        result.append(
            {
                "node_id": step.node_id,
                "step_id": step.step_id,
                "call_id": call.call_id,
                "input_digest": canonical_digest(call.params),
                "output_digest": canonical_digest(call.output),
                "receipt_digest": canonical_digest(call.to_dict()),
                "verification": copy.deepcopy(call.metadata["verification"]),
                "artifacts": [
                    artifact.to_dict()
                    for artifact in run.artifacts
                    if artifact.metadata.get("call_id") == call.call_id
                ],
            }
        )
    return result


def replacement_effects_safe(run: AgentRun, step: AgentStep) -> bool:
    """Idempotence is not evidence of absence when a different action will run."""
    from app.application.agent_orchestrator.result_verification import _binding_valid

    calls = [call for call in run.tool_calls if call.step_id == step.step_id]
    if not calls:
        return not step.attempt_count and not step.started_at
    for call in calls:
        if call.status == "running" or execution_result_outcome_unknown(
            call.output, include_execution=True
        ):
            return False
        contract = call.metadata.get("verification_contract")
        if not isinstance(contract, dict):
            return False
        original = replace(
            step, params=copy.deepcopy(call.params), output=copy.deepcopy(call.output)
        )
        try:
            valid = _binding_valid(
                run, original, call, run.metadata.get("runtime_context") or {}, contract
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if not valid or (
            contract.get("read_only") is not True
            and not (call.status == "failed" and execution_result_proven_not_executed(call.output))
        ):
            return False
    return True


def classify_local_failure(run: AgentRun, step: AgentStep) -> FailureResult:
    if step.status not in {"failed", "running", "retrying", "waiting_user"}:
        raise PlanRevisionError(
            "not_failed", "Only a failed or unresolved execution can be classified"
        )
    rows = execution_result_envelopes(step.output, include_execution=True)
    codes = [str(row.get("error_code") or "").lower() for row in rows]
    code = next((value for value in codes if value), "unclassified_failure")
    calls = [call for call in run.tool_calls if call.step_id == step.step_id]
    uncertain = execution_result_outcome_unknown(step.output, include_execution=True) or any(
        call.status == "running"
        or execution_result_outcome_unknown(call.output, include_execution=True)
        for call in calls
    )
    if not replacement_effects_safe(run, step):
        uncertain = True
    permission = {
        "permission_denied",
        "forbidden",
        "unauthorized",
        "approval_required",
        "access_revoked",
    }
    parameters = {
        "invalid_params",
        "validation_error",
        "invalid_arguments",
        "unresolved_param_reference",
        "schema_validation_failed",
        "tool_bad_request",
    }
    resources = {
        "budget_exceeded",
        "quota_exceeded",
        "resource_exhausted",
        "tool_billing_blocked",
        "rate_limited",
        "tool_rate_limited",
        "tool_concurrency_limited",
        "tool_circuit_open",
    }
    transient = {
        "temporarily_unavailable",
        "connection_refused",
        "service_unavailable",
        "timeout",
        "timed_out",
        "transport_error",
        "upstream_unavailable",
        "tool_unavailable",
        "tool_rate_limit_backend_unavailable",
    }
    permanent = {
        "not_found",
        "unsupported_operation",
        "capability_unavailable",
        "method_not_supported",
        "permanent_failure",
        "tool_not_found",
        "business_rule",
    }
    kind: Any = "unknown"
    strategy: Any = "wait"
    if uncertain:
        strategy = "reconcile"
    else:
        for known, category, recovery in (
            (permission, "permission", "wait"),
            (parameters, "parameter", "repair"),
            (resources, "resource", "wait"),
            (transient, "transient", "retry"),
            (permanent, "permanent", "redecompose"),
        ):
            if set(codes) & known:
                kind, strategy = category, recovery
                break
    completed = [row["node_id"] for row in frozen_verified_results(run)]
    failed = {item.node_id for item in run.steps if item.status == "failed"}
    successors: dict[str, set[str]] = {item.node_id: set() for item in run.steps}
    for item in run.steps:
        for source in item.depends_on:
            successors.setdefault(source, set()).add(item.node_id)
    roots = sorted(
        identity
        for identity in failed
        if not any(identity in _reachable(successors, {source}) for source in failed - {identity})
    )
    return FailureResult(
        node_id=step.node_id,
        step_id=step.step_id,
        kind=kind,
        strategy=strategy,
        outcome="unknown" if uncertain else "partial" if completed else "failed",
        root_node_ids=roots or [step.node_id],
        completed_node_ids=completed,
        evidence_call_ids=[call.call_id for call in calls],
        error_code=code,
    )


def plan_fingerprint(plan: PlanGraph) -> str:
    ordered, error = step_plan_nodes(plan)
    if error:
        raise PlanRevisionError("invalid_plan", error)
    signatures: dict[str, str] = {}
    for node in ordered:
        signatures[node.node_id] = canonical_digest(
            {
                "tool": node.tool_id,
                "action": node.action,
                "params": _map_references(node.params, signatures, semantic=True),
                "inputs": sorted(signatures[source] for source in set(node.depends_on)),
            }
        )
    routes = sorted(
        (signatures[node.node_id], signatures[target], canonical_digest(condition))
        for node in ordered
        for target, condition in [
            *([(node.next, {})] if node.next else []),
            *((branch.target, branch.condition) for branch in node.branches),
        ]
    )
    return str(canonical_digest({"nodes": sorted(signatures.values()), "routes": routes}))


def _check_schema(schema: dict[str, Any]) -> None:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise PlanRevisionError(
            "invalid_output_schema", "Replacement output schema is invalid"
        ) from exc
    # References could introduce network I/O or an unverifiable external contract.
    pending: list[Any] = [schema]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if "$ref" in item or "$dynamicRef" in item:
                raise PlanRevisionError(
                    "unresolved_output_schema", "Replacement schemas must be self-contained"
                )
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def _has_output_path(schema: dict[str, Any], path: str) -> bool:
    parts = re.findall(r"([\w\-\u4e00-\u9fff]+)|\[(\d+)\]", path)
    current = schema
    for field, index in parts:
        if index:
            if current.get("type") != "array" or current.get("minItems", 0) <= int(index):
                return False
            current = current.get("items") or {}
        else:
            if field not in (current.get("required") or []):
                return False
            current = (current.get("properties") or {}).get(field) or {}
        if not isinstance(current, dict) or not current:
            return False
    return bool(parts)


def validate_and_apply_revision(
    plan: PlanGraph, revision: PlanRevision, run: AgentRun
) -> PlanGraph:
    """Return a new graph; never mutate an original step, receipt, goal or plan."""
    try:
        canonical_digest(revision.model_dump())
    except (TypeError, ValueError, RecursionError) as exc:
        raise PlanRevisionError(
            "invalid_revision_payload", "Revision must be finite JSON data"
        ) from exc
    if error := validate_plan_graph(plan):
        raise PlanRevisionError("invalid_plan", error)
    current_version = (run.metadata.get("plan_revision") or {}).get("version", 0)
    if revision.base_version != current_version:
        raise PlanRevisionError(
            "stale_plan_version", "Revision does not target the active plan version"
        )
    if revision.goal_digest != goal_digest(run):
        raise PlanRevisionError("goal_changed", "Revision must preserve the original goal")
    old_nodes = {node.node_id: node for node in plan.nodes}
    new_nodes = {node.node_id: node.to_node() for node in revision.nodes}
    replaced = set(revision.replacements)
    if not replaced or not replaced <= set(old_nodes):
        raise PlanRevisionError(
            "invalid_replacement", "Replaced nodes must belong to the active plan"
        )
    if len(new_nodes) != len(revision.nodes) or set(new_nodes) & (
        set(old_nodes) | {step.node_id for step in run.steps}
    ):
        raise PlanRevisionError(
            "node_identity_reused",
            "New node identities must never reuse an executed or active identity",
        )
    assigned = [node for group in revision.replacements.values() for node in group]
    if sorted(assigned) != sorted(new_nodes) or not all(revision.replacements.values()):
        raise PlanRevisionError(
            "invalid_replacement", "Every new node must belong to exactly one replacement"
        )
    if set(revision.contracts) != set(new_nodes) or set(revision.output_sources) != replaced:
        raise PlanRevisionError(
            "missing_contract", "Each replacement needs output and acceptance contracts"
        )
    if any(node.next or node.branches for node in revision.nodes):
        raise PlanRevisionError(
            "routing_contract_changed",
            "Revisions preserve original routing; new conditional coverage needs independent approval",
        )
    steps = {step.node_id: step for step in run.steps}
    impact = failure_impact(plan, replaced)
    for identity in replaced:
        step = steps.get(identity)
        if step is None or step.status not in {"failed", "pending", "skipped"}:
            raise PlanRevisionError(
                "active_or_completed_step", "Running or completed work cannot be replaced"
            )
        if execution_result_outcome_unknown(
            step.output, include_execution=True
        ) or not replacement_effects_safe(run, step):
            raise PlanRevisionError(
                "reconciliation_required", "Original effects must be reconciled before replacement"
            )
    failures = {
        step.node_id for step in run.steps if step.status == "failed" and step.node_id in old_nodes
    }
    if (
        not failures
        or not (replaced & failures)
        or not replaced <= set(failure_impact(plan, failures).affected_node_ids)
    ):
        raise PlanRevisionError(
            "unrelated_replacement",
            "Revision must replace a failed node and remain inside its affected subgraph",
        )
    if any(
        steps[identity].status in {"completed", "running"}
        for identity in impact.affected_node_ids
        if identity not in replaced and identity in steps
    ):
        raise PlanRevisionError(
            "affected_result_requires_reverification",
            "Changed inputs invalidate downstream result reuse",
        )
    for contract in revision.contracts.values():
        if not all(item.strip() for item in [*contract.goal_refs, *contract.acceptance]):
            raise PlanRevisionError(
                "missing_contract", "Goal and acceptance references cannot be empty"
            )
        _check_schema(contract.output_schema)
    prior_contracts = _contracts(plan)
    entries: dict[str, str] = {}
    for identity, group in revision.replacements.items():
        source = revision.output_sources[identity]
        if source not in group:
            raise PlanRevisionError(
                "invalid_output_source", "Output source must belong to the replacement"
            )
        original = old_nodes[identity]
        prior = prior_contracts.get(identity) or {}
        goal_refs = set(prior.get("goal_refs") or [identity])
        coverage = set().union(*(set(revision.contracts[node].goal_refs) for node in group))
        acceptance = set().union(*(set(revision.contracts[node].acceptance) for node in group))
        if coverage != goal_refs or not set(prior.get("acceptance") or []) <= acceptance:
            raise PlanRevisionError(
                "goal_coverage_lost", "Replacement omitted or changed required original work"
            )
        if (
            prior.get("output_schema") is not None
            and prior["output_schema"] != revision.contracts[source].output_schema
        ):
            raise PlanRevisionError(
                "incompatible_output",
                "Replacement output must preserve the frozen downstream schema",
            )
        roots = [node for node in group if not set(new_nodes[node].depends_on) & set(group)]
        if not roots:
            raise PlanRevisionError("invalid_replacement", "Replacement has no entry node")
        incoming_routes = any(
            node.next == identity or any(branch.target == identity for branch in node.branches)
            for node in plan.nodes
        )
        if incoming_routes and len(roots) != 1:
            raise PlanRevisionError(
                "ambiguous_branch_entry", "Conditional replacement needs one entry node"
            )
        entries[identity] = roots[0]
        for root in roots:
            new_nodes[root].depends_on = list(
                dict.fromkeys([*new_nodes[root].depends_on, *original.depends_on])
            )
        sink = new_nodes[source]
        if original.next or original.branches:
            if sink.next or sink.branches:
                raise PlanRevisionError(
                    "routing_contract_changed",
                    "Replacement cannot override original branch routing",
                )
            sink.next, sink.branches = original.next, copy.deepcopy(original.branches)
        predecessors = {node: set(new_nodes[node].depends_on) & set(group) for node in group}
        if _reachable(predecessors, {source}) != set(group):
            raise PlanRevisionError(
                "uncovered_replacement_output",
                "Output source must depend on every replacement task",
            )
    candidate = copy.deepcopy(plan)
    candidate.nodes = [copy.deepcopy(node) for node in plan.nodes if node.node_id not in replaced]
    candidate.nodes.extend(new_nodes.values())
    for node in candidate.nodes:
        node.depends_on = list(
            dict.fromkeys(revision.output_sources.get(source, source) for source in node.depends_on)
        )
        node.params = _map_references(node.params, revision.output_sources)
        node.next = entries.get(node.next, node.next) if node.next is not None else None
        for branch in node.branches:
            branch.target = entries.get(branch.target, branch.target)
        if error := validate_plan_references(node.params, set(node.depends_on)):
            raise PlanRevisionError("invalid_reference", error)
    if error := validate_plan_graph(candidate):
        raise PlanRevisionError("invalid_plan", error)
    for node in plan.nodes:
        if node.node_id in replaced:
            continue
        for source, path in _references(node.params):
            if source in replaced and not _has_output_path(
                revision.contracts[revision.output_sources[source]].output_schema, path
            ):
                raise PlanRevisionError(
                    "incompatible_output",
                    "Replacement does not guarantee a required downstream field",
                )
    candidate.metadata["node_contracts"] = {
        **{
            key: copy.deepcopy(value)
            for key, value in prior_contracts.items()
            if key not in replaced
        },
        **{key: value.model_dump() for key, value in revision.contracts.items()},
    }
    aliases = candidate.metadata.get("output_sources") or {}
    candidate.metadata["output_sources"] = {
        **{key: revision.output_sources.get(value, value) for key, value in aliases.items()},
        **revision.output_sources,
    }
    if "approval_required_node_ids" in plan.metadata:
        approvals = plan.metadata["approval_required_node_ids"]
        if not isinstance(approvals, list) or any(
            not isinstance(identity, str) or identity not in old_nodes for identity in approvals
        ):
            raise PlanRevisionError(
                "invalid_approval_contract", "Original approval node obligations are invalid"
            )
        required = list(
            dict.fromkeys(
                replacement
                for identity in approvals
                for replacement in revision.replacements.get(identity, [identity])
            )
        )
        candidate.metadata["approval_required_node_ids"] = required
        for node in candidate.nodes:
            if node.node_id in required:
                node.risk = "high"
    return candidate
