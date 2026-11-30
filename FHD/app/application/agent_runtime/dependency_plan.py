"""Model proposals join the existing MCP, PlanGraph and original child receipts.

This adapter declares a graph and guards native action submission. It does not
run tools, create another queue, or turn planning into business evidence.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from pydantic import ValidationError

from app.application.workflow.dependency_contracts import (
    DependencyEvidence,
    DependencyVerdict,
    control_predecessors,
    dependency_evidence_key,
    evaluate_control_dependencies,
    evaluate_node_dependencies,
    node_dependency_sources,
)
from app.application.workflow.workflow_types import (
    Branch,
    PlanGraph,
    WorkflowNode,
    plan_fingerprint,
    plan_from_dict,
    plan_to_dict,
    validate_plan_graph,
)
from app.domain.task_lifecycle.goal_review_models import PlanToolAction, goal_source_catalogue


def action_plan_nodes(calls: list[dict[str, Any]]) -> list[WorkflowNode]:
    """Preserve the same structured dependency fields in planning and goal review."""
    return [
        WorkflowNode(
            **{
                key: copy.deepcopy(call[key])
                for key in (
                    "node_id",
                    "tool_id",
                    "action",
                    "params",
                    "depends_on",
                    "condition",
                    "input_bindings",
                    "join",
                    "join_threshold",
                    "parent_node_id",
                    "next",
                )
                if key in call
            },
            branches=[
                Branch(target=branch["target"], condition=copy.deepcopy(branch["condition"]))
                for branch in call.get("branches", [])
            ],
        )
        for call in calls
    ]


def verify_plan_capabilities(
    binding: Any,
    calls: list[dict[str, Any]],
    *,
    require_documented_params: bool = False,
) -> tuple[list[dict[str, str]], str]:
    from app.application.agent_orchestrator.param_references import (
        host_reference_params,
        unresolved_placeholders,
        validate_plan_references,
    )
    from app.application.agent_orchestrator.tool_spec import validate_tool_call
    from app.application.workflow.dependency_contracts import node_dependency_sources
    from app.application.workflow.planning_graph_policy import validate_required_params
    from app.application.workflow.workflow_types import PlanGraph, validate_plan_graph
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from app.infrastructure.xiaox.tools import XiaoxToolBridge, action_schema_violation

    if len(calls) > 64:
        return [], "单次方案最多核对 64 项动作，请保留未核对项目"
    nodes = action_plan_nodes(calls)
    plan = PlanGraph(binding.run.run_id, binding.run.message, nodes=nodes)
    if error := validate_plan_graph(plan):
        return [], error
    proofs: list[dict[str, str]] = []
    registry: dict[str, Any] = {}
    for node, call in zip(nodes, calls, strict=True):
        identity = f"{node.tool_id}.{node.action}"
        try:
            params = XiaoxToolBridge.action_parameters(call)
            spec = XiaoxToolBridge.authorized_action_spec(binding, call)
        except XiaoxBindingError as exc:
            return [], f"方案动作 {identity}：{exc}。请按当前账号能力目录和契约修订。"
        if (node.tool_id, node.action) != (spec.tool_id, spec.action):
            return [], f"方案动作 {identity} 与真实契约标识不一致"
        if call.get("schema_digest") and call["schema_digest"] != spec.schema_digest:
            return [], f"方案动作 {identity} 的契约摘要已变化"
        registry.setdefault(spec.tool_id, {"actions": {}})["actions"][spec.action] = spec.to_dict()
        schema = spec.input_schema
        properties = schema.get("properties")
        if (
            require_documented_params
            and isinstance(properties, dict)
            and schema.keys().isdisjoint(
                {
                    "additionalProperties",
                    "patternProperties",
                    "unevaluatedProperties",
                    "allOf",
                    "anyOf",
                    "oneOf",
                    "$ref",
                }
            )
            and params.keys() - properties.keys()
        ):
            return [], f"方案动作 {identity} 包含契约中未登记的参数"
        host_params, _ = host_reference_params(node.tool_id, node.action, params)
        dependencies = node_dependency_sources(node)
        if error := validate_plan_references(host_params, dependencies):
            return [], f"方案动作 {identity}：{error}"
        validation = validate_tool_call(
            node.tool_id,
            node.action,
            params,
            allow_references_from=dependencies,
            allow_missing_fields=set(node.input_bindings),
            resolved_spec=spec,
        )
        if not validation.ok:
            return [], f"方案动作 {identity}：{validation.message}"
        if (
            not node.input_bindings
            and not unresolved_placeholders(host_params)
            and (violation := action_schema_violation(spec, params))
        ):
            return [], f"方案动作 {identity} 参数不符合当前契约，字段路径 {violation['path']}"
        if call["approval_required"] != spec.approval_required:
            return [], f"方案动作 {identity} 的审批说明与当前契约不符"
        proofs.append({"call_digest": canonical_digest(call), "schema_digest": spec.schema_digest})
    if any(node.input_bindings for node in nodes) and (
        error := validate_required_params(plan, registry)
    ):
        return [], error
    return proofs, ""


def prepare_dependency_plan(bridge: Any, binding: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    from app.infrastructure.xiaox.binding import XiaoxBindingError, canonical_digest

    raw = arguments.get("nodes")
    if set(arguments) != {"nodes"} or not isinstance(raw, list) or not 1 <= len(raw) <= 64:
        raise XiaoxBindingError("invalid_plan", "依赖图必须包含 1 至 64 个结构化动作")
    try:
        calls = [PlanToolAction.model_validate(item).model_dump() for item in raw]
    except ValidationError as exc:
        raise XiaoxBindingError("invalid_plan", "依赖图动作合同无效") from exc
    proofs, error = verify_plan_capabilities(binding, calls, require_documented_params=True)
    if error:
        raise XiaoxBindingError("invalid_plan", error)
    nodes = action_plan_nodes(calls)
    sources = goal_source_catalogue(binding.run.metadata["runtime_goal_contract"])
    source_text = {key: value["text"] for key, value in sources.items()}
    specs = {
        node.node_id: bridge.authorized_action_spec(binding, call)
        for node, call in zip(nodes, calls, strict=True)
    }
    for spec in specs.values():
        source_text[f"capability:{spec.tool_id}.{spec.action}"] = json.dumps(
            spec.to_dict(), ensure_ascii=False, sort_keys=True
        )
    proposed = PlanGraph(binding.run_id, binding.run.message, nodes=nodes)
    for node, call in zip(nodes, calls, strict=True):
        spec = specs[node.node_id]
        if call["schema_digest"] != spec.schema_digest:
            raise XiaoxBindingError("schema_changed", "请先读取图中每项能力的当前契约摘要")
        origins = call["provenance"]
        if not origins or any(
            origin["source_excerpt"] not in source_text.get(origin["source_id"], "")
            for origin in origins
        ):
            raise XiaoxBindingError(
                "plan_source_missing", "每个节点必须引用当前目标或工具合同原文并说明依赖理由"
            )
        required = node_dependency_sources(node) | {
            source.node_id for source in control_predecessors(proposed, node)
        }
        explained = {origin["upstream"] for origin in origins if origin["upstream"]}
        if explained != required:
            raise XiaoxBindingError(
                "plan_source_missing", "每条依赖必须说明对应上游身份和来源，不能添加图外理由"
            )
        node.risk, node.idempotent = spec.risk, spec.idempotent
    plan = PlanGraph(
        f"dependency_{binding.run_id}",
        binding.run.message,
        nodes=nodes,
        metadata={
            "source": "codex_model_proposal",
            "goal_digest": binding.run.metadata["runtime_goal_contract"]["digest"],
            "provenance": {call["node_id"]: call["provenance"] for call in calls},
            "schema_digests": {identity: spec.schema_digest for identity, spec in specs.items()},
        },
    )
    if graph_error := validate_plan_graph(plan):
        raise XiaoxBindingError("invalid_plan", graph_error)
    snapshot, digest = plan_to_dict(plan), plan_fingerprint(plan)

    def persist(run: Any, metadata: dict[str, Any]) -> None:
        existing = metadata.get("dependency_plan")
        if existing is not None:
            if existing != snapshot:
                raise XiaoxBindingError(
                    "plan_conflict", "原任务已绑定依赖图；改图须通过保留原回执的版本修订入口"
                )
            return
        by_id = {node.node_id: node for node in nodes}
        if metadata.get("calls"):
            raise XiaoxBindingError("plan_conflict", "原任务已经派发动作，不能追溯覆盖其依赖合同")
        metadata["dependency_plan"] = copy.deepcopy(snapshot)
        metadata["dependency_plan_sha256"] = digest
        run.add_event(
            "workflow.dependency_plan_prepared",
            "模型依赖提案已通过当前能力与来源校验",
            {
                "plan_id": plan.plan_id,
                "revision": plan.revision,
                "plan_sha256": digest,
                "node_ids": list(by_id),
                "execution_started": False,
            },
        )

    saved = bridge.store.update(binding.run_id, persist, generation=binding.metadata["generation"])
    facts = dependency_plan_observations(bridge, saved)
    publish_dependency_plan(bridge, saved, facts)
    return {
        "success": True,
        "prepared": True,
        "verified": False,
        "plan_id": plan.plan_id,
        "revision": plan.revision,
        "plan_sha256": digest,
        "node_ids": [node.node_id for node in nodes],
        "call_id_rule": "call_id equals node_id",
        "contract_proof": canonical_digest(proofs),
        "ready": facts["ready"],
    }


def dependency_plan_observations(bridge: Any, binding: Any) -> dict[str, Any]:
    from app.application.agent_orchestrator.dependency_runtime import (
        dependency_context,
        resource_dependency_evidence,
    )
    from app.application.agent_orchestrator.result_verification import verified_step_output
    from app.infrastructure.xiaox.binding import XiaoxBindingError, canonical_digest
    from app.infrastructure.xiaox.receipts import read_call_receipt

    plan = plan_from_dict(binding.metadata.get("dependency_plan"))
    if (
        plan is None
        or validate_plan_graph(plan)
        or plan_fingerprint(plan) != binding.metadata.get("dependency_plan_sha256")
    ):
        raise XiaoxBindingError("invalid_plan", "原任务依赖图或指纹无效")
    # Read-only projection lets existing authenticated clock/child adapters inspect
    # the graph. Child action verification remains owned by the original child.
    observed = copy.deepcopy(binding.run)
    observed.metadata["plan"] = plan_to_dict(plan)
    facts = dependency_context(observed, bridge.store.repository, include_resources=False)
    facts["statuses"] = {node.node_id: "pending" for node in plan.nodes}
    facts["outputs"], facts["output_versions"] = {}, {}
    receipts = {}
    for node in plan.nodes:
        call = binding.metadata.get("calls", {}).get(node.node_id)
        if call is None:
            continue
        bridge.authorized_action_spec(binding, call)
        receipt = read_call_receipt(bridge.store, binding, call)
        receipts[node.node_id] = {
            "call_id": node.node_id,
            "child_run_id": receipt.get("run_id", ""),
            "child_updated_at": receipt.get("child_updated_at", ""),
            "fingerprint": call.get("fingerprint", ""),
        }
        state = str(receipt.get("status") or "unknown")
        facts["statuses"][node.node_id] = state
        child = bridge.store.repository.get(str(call.get("child_run_id") or ""))
        if (
            child is None
            or child.updated_at != receipt.get("child_updated_at")
            or len(child.steps) != 1
        ):
            facts["statuses"][node.node_id] = "unknown"
            continue
        if child.status == "completed" and receipt.get("verified") is not True:
            state = facts["statuses"][node.node_id] = "unknown"
        child_facts = dependency_context(child, bridge.store.repository, include_resources=False)
        for record in child_facts["evidence"].values():
            if record.kind in {"approval", "artifact"} and record.source == child.steps[0].node_id:
                key = dependency_evidence_key(record.kind, node.node_id, record.key)
                facts["evidence"][key] = DependencyEvidence(
                    record.kind,
                    record.key,
                    facts["scope"],
                    record.receipt_id,
                    node.node_id,
                    record.version,
                    record.state,
                )
        if not (state == "completed" and receipt.get("verified") is True):
            if state == "completed":
                facts["statuses"][node.node_id] = "unknown"
            continue
        output = verified_step_output(child, child.steps[0])
        if output.get("success") is not True:
            facts["statuses"][node.node_id] = "unknown"
            continue
        version = canonical_digest(output)
        facts["outputs"][node.node_id] = output
        facts["output_versions"][node.node_id] = version
        key = dependency_evidence_key("verification", node.node_id, "result")
        facts["evidence"][key] = DependencyEvidence(
            "verification", "result", facts["scope"], child.run_id, node.node_id, version
        )
    facts["evidence"].update(
        resource_dependency_evidence(binding.run, bridge.store.repository, plan, facts)
    )
    decisions, control_evidence = {}, {}
    # This is the same bounded predicate propagation as the graph scheduler;
    # it performs no execution and never creates a call for a skipped node.
    for _ in range(len(plan.nodes) + 1):
        changed = False
        for node in plan.nodes:
            if facts["statuses"][node.node_id] == "skipped":
                continue
            control = (
                evaluate_control_dependencies(plan, node, facts["statuses"], facts["outputs"])
                if facts["statuses"][node.node_id] == "pending"
                else None
            )
            decisions[node.node_id] = control or evaluate_node_dependencies(
                plan,
                node,
                facts["statuses"],
                facts["outputs"],
                facts["evidence"],
                scope=facts["scope"],
                output_versions=facts["output_versions"],
                validate=False,
            )
            incoming = control_predecessors(plan, node)
            if control is not None or (incoming and facts["statuses"][node.node_id] == "pending"):
                sources = (
                    control.sources
                    if control is not None
                    else tuple(source.node_id for source in incoming)
                )
                control_evidence[node.node_id] = {
                    "state": control.state if control is not None else "selected",
                    "sources": list(sources),
                    "original_receipts": {
                        identity: {
                            **receipts[identity],
                            "output_version": facts["output_versions"].get(identity, ""),
                        }
                        for identity in sources
                        if identity in receipts
                    },
                }
                if control is not None and control.state == "skipped":
                    facts["statuses"][node.node_id] = "skipped"
                    changed = True
        if not changed:
            break
    for node in plan.nodes:
        if ({node.node_id} | node_dependency_sources(node)) & facts["invalidated"]:
            decisions[node.node_id] = DependencyVerdict(
                "invalid",
                ("原任务依赖已失效，须核对原始事实",),
                tuple(sorted(node_dependency_sources(node))),
            )
    return {
        "plan": plan,
        **facts,
        "decisions": decisions,
        "control_evidence": control_evidence,
        "ready": [key for key, value in decisions.items() if value.ready],
    }


def publish_dependency_plan(bridge: Any, binding: Any, facts: dict[str, Any] | None = None) -> None:
    """Project only observed graph state into the existing trace, without tool parameters."""
    from app.application.agent_orchestrator.dependency_runtime import dependency_projection
    from app.application.workflow.resource_policy import critical_path
    from app.infrastructure.xiaox.binding import canonical_digest

    if binding.metadata.get("dependency_plan") is None:
        return
    facts = facts or dependency_plan_observations(bridge, binding)
    observed = copy.deepcopy(binding.run)
    observed.metadata["plan"] = plan_to_dict(facts["plan"])
    decisions = {
        key: {"state": value.state, "reasons": list(value.reasons)}
        for key, value in facts["decisions"].items()
    }
    projection = dependency_projection(observed, decisions)
    projection["control_evidence"] = copy.deepcopy(facts.get("control_evidence", {}))
    for node in projection["nodes"]:
        node["status"] = facts["statuses"].get(node["node_id"], "pending")
    projection["critical_path"] = critical_path(
        facts["plan"],
        completed=[
            key for key, value in facts["statuses"].items() if value in {"completed", "skipped"}
        ],
    )
    digest = canonical_digest(projection)
    observed_calls = binding.metadata.get("calls")

    def record(run: Any, metadata: dict[str, Any]) -> None:
        # A newer parent call observation must not receive an older projection
        # with a larger sequence. The next normal receipt read will project it.
        if metadata.get("calls") != observed_calls or run.updated_at != binding.run.updated_at:
            return
        if run.metadata.get("dependency_projection_sha256") != digest:
            run.metadata["dependency_projection_sha256"] = digest
            run.add_event(
                "workflow.dependencies",
                "原生动作依赖已按原子任务回执重新判定",
                {**projection, "sequence": len(run.events) + 1},
            )

    bridge.store.update(binding.run_id, record, generation=binding.metadata["generation"])


def guard_prepared_action(
    bridge: Any, binding: Any, arguments: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
    """Resolve only original bound facts before the normal permission/budget/claim path."""
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    binding = bridge.store.check_current(binding.run_id, generation=binding.metadata["generation"])
    digest = binding.metadata.get("dependency_plan_sha256")
    if binding.metadata.get("dependency_plan") is None:
        if digest is not None:
            raise XiaoxBindingError("invalid_plan", "原任务依赖图缺失")
        return arguments, None, ""
    facts = dependency_plan_observations(bridge, binding)
    publish_dependency_plan(bridge, binding, facts)
    identity = str(arguments.get("call_id") or "")
    node = next((item for item in facts["plan"].nodes if item.node_id == identity), None)
    if node is None or (arguments.get("tool_id"), arguments.get("action")) != (
        node.tool_id,
        node.action,
    ):
        raise XiaoxBindingError("plan_action_mismatch", "动作身份不属于原任务的冻结依赖图")
    expected_digest = facts["plan"].metadata["schema_digests"][identity]
    if arguments.get("schema_digest") != expected_digest:
        raise XiaoxBindingError("schema_changed", "动作契约与已绑定依赖图不同，须重新核对原计划")
    original = binding.metadata.get("calls", {}).get(identity)
    if original is not None:
        # A repeated call only reads its original receipt; it does not need a
        # fresh ready verdict and must never regenerate its business parameters.
        if arguments.get("params") not in (node.params, original["params"]):
            raise XiaoxBindingError("call_conflict", "重复调用不能改变原冻结参数")
        return {**arguments, "params": copy.deepcopy(original["params"])}, None, digest
    if arguments.get("params") != node.params:
        raise XiaoxBindingError("plan_action_mismatch", "参数必须与模型已提交并校验的节点合同一致")
    if ({node.node_id} | node_dependency_sources(node)) & facts["invalidated"]:
        return (
            arguments,
            {
                "success": False,
                "verified": False,
                "status": "not_started",
                "error_code": "dependency_invalidated",
                "dependency_state": "invalid",
                "message": "原任务依赖已失效，须核对原始事实",
            },
            digest,
        )
    decision = facts["decisions"][identity]
    if not decision.ready:
        return (
            arguments,
            {
                "success": False,
                "verified": False,
                "status": "not_started",
                "error_code": "dependency_not_ready",
                "dependency_state": decision.state,
                "reasons": list(decision.reasons),
                "plan_id": facts["plan"].plan_id,
                "revision": facts["plan"].revision,
                "ready": facts["ready"],
            },
            digest,
        )
    from app.application.agent_orchestrator.dependency_runtime import bind_dependency_inputs
    from app.application.workflow.dependency_contracts import DependencyBindingError

    try:
        params = bind_dependency_inputs(
            node, facts, bridge.authorized_action_spec(binding, arguments)
        )
    except DependencyBindingError as exc:
        return (
            arguments,
            {
                "success": False,
                "verified": False,
                "status": "not_started",
                "error_code": "dependency_binding_invalid",
                "dependency_state": "invalid",
                "message": str(exc),
            },
            digest,
        )
    return {**arguments, "params": params}, None, digest
