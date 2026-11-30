"""Dependency contracts use real graphlib/JSON Schema, no model-supplied authority."""

import copy
import hashlib
import itertools
import json
from dataclasses import replace

import pytest

from app.application.workflow.dependency_contracts import (
    DependencyBindingError,
    DependencyEvidence,
    DependencyScope,
    bind_inputs,
    branch_condition_matches,
    dependency_evidence_key,
    evaluate_branch,
    evaluate_control_dependencies,
    evaluate_node_dependencies,
    node_dependency_sources,
    resolve_successor,
)
from app.application.workflow.workflow_types import (
    Branch,
    PlanGraph,
    WorkflowNode,
    plan_fingerprint,
    plan_from_dict,
    plan_to_dict,
    step_plan_nodes,
    validate_plan_graph,
)


def node(identity, **kwargs):
    return WorkflowNode(identity, "business_db", "read", **kwargs)


def plan_for(target, *sources):
    return PlanGraph("dependency-contract", "verify dependencies", nodes=[target, *sources])


def status(source):
    return {"kind": "status", "source": source, "is": "completed"}


def binding(**kwargs):
    return {"source": "a", "path": "/data/0/id", "schema": {"type": "integer"}, **kwargs}


@pytest.mark.parametrize(
    ("condition", "output", "expected"),
    [
        ({"key": "flag", "equals": True}, {"flag": True}, True),
        ({"key": "flag", "equals": True}, {}, False),
        ({"key": "flag", "value": False}, {"flag": False}, True),
        ({"key": "flag", "equals": None, "value": True}, {}, True),
        ({"key": "flag"}, {"flag": None}, True),
        ({"key": "flag", "equals": False}, {"flag": 0}, True),
        ({"key": 3, "equals": None}, {}, False),
        (None, {}, False),
    ],
)
def test_shared_routing_retains_legacy_condition_semantics(condition, output, expected):
    assert branch_condition_matches(condition, output) is expected


def test_shared_routing_retains_first_match_default_and_none_semantics():
    router = node(
        "router",
        branches=[
            Branch("first", {"key": "flag", "equals": True}),
            Branch("second", {"key": "flag", "value": True}),
        ],
        next="default",
    )
    assert evaluate_branch(router, {"flag": True}) == "first"
    assert resolve_successor(router, {"flag": True}) == "first"
    assert resolve_successor(router, {"flag": False}) == "default"
    assert resolve_successor(router, None) == "default"
    router.next = None
    assert resolve_successor(router, {"flag": False}) is None
    router.branches[0].condition = {"key": "flag", "equals": None}
    assert resolve_successor(router, None) == "first"


def test_shared_routing_does_not_hide_condition_errors():
    with pytest.raises(AttributeError):
        branch_condition_matches({"key": "flag", "equals": True}, None)


@pytest.mark.parametrize(
    "source_status,output,expected",
    [
        ("pending", {"flag": False}, "waiting"),
        ("unknown", {"flag": False}, "waiting"),
        ("failed", {"flag": False}, "blocked"),
        ("cancelled", {"flag": False}, "blocked"),
        ("completed", None, "invalid"),
        ("completed", {"flag": True}, "skipped"),
        ("completed", {"flag": False}, None),
    ],
)
def test_shared_control_verdict_requires_original_completed_route(source_status, output, expected):
    router = node("router", branches=[Branch("yes", {"key": "flag", "equals": True})], next="no")
    yes, no = node("yes"), node("no")
    plan = plan_for(router, yes, no)
    verdict = evaluate_control_dependencies(plan, no, {"router": source_status}, {"router": output})
    assert (verdict.state if verdict is not None else None) == expected


def test_legacy_wire_and_approval_digest_are_preserved():
    original = {
        "plan_id": "legacy",
        "intent": "test",
        "todo_steps": [],
        "risk_level": "low",
        "metadata": {"owner": {"task_id": "owned"}},
        "nodes": [
            {
                "node_id": "a",
                "tool_id": "business_db",
                "action": "read",
                "params": {"nested": [1]},
                "risk": "low",
                "idempotent": False,
                "description": "",
                "depends_on": [],
                "next": None,
                "branches": [],
            }
        ],
    }
    restored = plan_from_dict(original)
    assert restored.protocol_version == 1
    assert plan_to_dict(restored) == original
    assert (
        plan_fingerprint(restored)
        == hashlib.sha256(
            json.dumps(original, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    restored.nodes[0].params["nested"].append(2)
    restored.metadata["owner"]["task_id"] = "changed"
    assert original["nodes"][0]["params"]["nested"] == [1]
    assert original["metadata"]["owner"]["task_id"] == "owned"


def test_v2_roundtrip_preserves_all_contracts_and_changes_fingerprint():
    target = node(
        "c",
        condition={"any": [status("a"), status("b")]},
        parent_node_id="a",
        input_bindings={"record": binding(version="sha-1")},
        depends_on=["a", "b"],
        join="quorum",
        join_threshold=1,
    )
    plan = plan_for(target, node("a"), node("b"))
    plan.revision, plan.previous_revision = 2, 1
    encoded = plan_to_dict(plan)
    restored = plan_from_dict(encoded)
    assert restored == plan
    assert node_dependency_sources(target) == {"a", "b"}
    assert plan_fingerprint(restored) == plan_fingerprint(plan)
    restored.nodes[0].input_bindings["record"]["version"] = "sha-2"
    assert plan_fingerprint(restored) != plan_fingerprint(plan)
    assert encoded["nodes"][0]["input_bindings"]["record"]["version"] == "sha-1"


@pytest.mark.parametrize("operator", ["all", "any", "at_least"])
def test_boolean_contract_exhaustively_preserves_unknown(operator):
    children = [status(identity) for identity in ("a", "b", "c")]
    expression = {operator: {"count": 2, "of": children} if operator == "at_least" else children}
    target = node("d", condition=expression)
    plan = plan_for(target, node("a"), node("b"), node("c"))
    threshold = {"all": 3, "any": 1, "at_least": 2}[operator]
    for states in itertools.product(("completed", "failed", "unknown", "pending"), repeat=3):
        verdict = evaluate_node_dependencies(
            plan, target, dict(zip(("a", "b", "c"), states, strict=True)), {}
        )
        certain = states.count("completed")
        possible = 3 - states.count("failed")
        expected = (
            "ready" if certain >= threshold else ("blocked" if possible < threshold else "waiting")
        )
        assert verdict.state == expected, (operator, states, verdict)


@pytest.mark.parametrize(
    "source_state,expected",
    [("completed", "blocked"), ("failed", "ready"), ("unknown", "waiting"), ("pending", "waiting")],
)
def test_negation_is_three_valued(source_state, expected):
    target = node("b", condition={"not": status("a")})
    verdict = evaluate_node_dependencies(
        plan_for(target, node("a")), target, {"a": source_state}, {}
    )
    assert verdict.state == expected


@pytest.mark.parametrize("rule", ["all_success", "any_success", "all_done", "quorum"])
def test_join_rules_distinguish_skipped_cancelled_failed_unknown(rule):
    target = node(
        "d", depends_on=["a", "b", "c"], join=rule, join_threshold=2 if rule == "quorum" else 1
    )
    plan = plan_for(target, node("a"), node("b"), node("c"))
    for states in itertools.product(
        ("completed", "failed", "cancelled", "skipped", "unknown"), repeat=3
    ):
        verdict = evaluate_node_dependencies(
            plan, target, dict(zip(("a", "b", "c"), states, strict=True)), {}
        )
        certain = (
            sum(state != "unknown" for state in states)
            if rule == "all_done"
            else states.count("completed")
        )
        possible = certain + states.count("unknown")
        threshold = {"all_success": 3, "all_done": 3, "any_success": 1, "quorum": 2}[rule]
        assert verdict.state == (
            "ready" if certain >= threshold else ("blocked" if possible < threshold else "waiting")
        ), (rule, states, verdict)


@pytest.mark.parametrize("source", ["condition", "binding", "control"])
def test_every_dependency_identity_participates_in_dag_validation(source):
    a, b = node("a"), node("b", depends_on=["a"])
    if source == "condition":
        a.condition = status("b")
    elif source == "binding":
        a.input_bindings = {"id": binding(source="b")}
    else:
        b.next = "a"
    plan = plan_for(a, b)
    assert "环" in validate_plan_graph(plan)
    assert evaluate_node_dependencies(plan, a, {}, {}).state == "invalid"


def test_containment_is_validated_separately_and_does_not_add_execution_edges():
    a, b = node("a"), node("b", parent_node_id="a")
    plan = plan_for(b, a)
    ordered, error = step_plan_nodes(plan)
    assert error is None and [item.node_id for item in ordered] == ["b", "a"]
    assert evaluate_node_dependencies(plan, b, {"a": "unknown"}, {}).ready
    a.parent_node_id = "b"
    assert "包含关系形成环" in validate_plan_graph(plan)


@pytest.mark.parametrize(
    "condition",
    [
        True,
        {"all": []},
        {"any": [status("a")], "not": status("a")},
        {"kind": "status", "source": "missing"},
        {"kind": "status", "source": "b"},
        {"kind": ["status"]},
        {"kind": "status", "source": "a", "is": []},
        {"at_least": {"count": True, "of": [status("a")]}},
        {"kind": "event", "key": "approval", "satisfied": True},
    ],
)
def test_malformed_or_undeclared_conditions_fail_closed(condition):
    target = node("b", condition=condition)
    plan = plan_for(target, node("a"))
    assert validate_plan_graph(plan)
    assert evaluate_node_dependencies(plan, target, {}, {}).state == "invalid"


@pytest.mark.parametrize("reverse", [False, True])
def test_admission_leaf_cannot_borrow_another_nodes_resource_observation(reverse):
    owner = node("owner", condition={"kind": "resource", "key": "admission:owner"})
    borrower = node("borrower", condition={"not": copy.deepcopy(owner.condition)})
    plan = plan_for(owner, borrower) if reverse else plan_for(borrower, owner)
    scope = DependencyScope("user", "tenant", "task")
    evidence = {
        dependency_evidence_key("resource", "", "admission:owner"): DependencyEvidence(
            "resource", "admission:owner", scope, "host-observation"
        )
    }
    assert "资源准入条件" in validate_plan_graph(plan)
    assert (
        evaluate_node_dependencies(plan, borrower, {}, {}, evidence, scope=scope).state == "invalid"
    )
    borrower.condition = {"kind": "resource", "key": "admission:borrower"}
    assert validate_plan_graph(plan) is None
    assert (
        evaluate_node_dependencies(plan, borrower, {}, {}, evidence, scope=scope).state == "waiting"
    )
    assert evaluate_node_dependencies(plan, owner, {}, {}, evidence, scope=scope).ready


def test_condition_size_and_depth_are_bounded_before_evaluation():
    condition = status("a")
    for _ in range(18):
        condition = {"not": condition}
    for invalid in (condition, {"any": [status("a")] * 129}):
        assert validate_plan_graph(plan_for(node("b", condition=invalid), node("a")))


@pytest.mark.parametrize("kind", ["artifact", "approval", "verification", "event", "resource"])
def test_only_exact_scoped_original_receipts_release_evidence_dependencies(kind):
    scope = DependencyScope("owner", "tenant", "task", "mod", "parent")
    leaf = {"kind": kind, "source": "a", "key": "accepted", "version": "v2"}
    target = node("b", condition=leaf)
    plan = plan_for(target, node("a"))
    key = dependency_evidence_key(kind, "a", "accepted")
    record = DependencyEvidence(
        kind, "accepted", scope, "receipt-original", source="a", version="v2"
    )
    assert evaluate_node_dependencies(
        plan, target, {"a": "completed"}, {}, {key: record}, scope=scope
    ).ready
    for altered in (
        {"satisfied": True},
        replace(record, receipt_id=""),
        replace(record, version="v1"),
        replace(record, source="b"),
        replace(record, key="different"),
    ):
        assert (
            evaluate_node_dependencies(plan, target, {}, {}, {key: altered}, scope=scope).state
            == "invalid"
        )
    for field in ("user_id", "tenant_id", "task_id", "mod_id", "parent_task_id"):
        foreign = replace(scope, **{field: "foreign"})
        assert (
            evaluate_node_dependencies(
                plan, target, {}, {}, {key: replace(record, scope=foreign)}, scope=scope
            ).state
            == "invalid"
        )
    assert evaluate_node_dependencies(plan, target, {}, {}, {}, scope=scope).state == "waiting"
    target.condition = {"not": leaf}
    assert evaluate_node_dependencies(plan, target, {}, {}, {}, scope=scope).state == "waiting"


def test_evidence_key_cannot_alias_delimiter_containing_business_keys():
    assert dependency_evidence_key("event", "a:b", "c") != dependency_evidence_key(
        "event", "a", "b:c"
    )


def test_binding_preserves_types_versions_and_original_outputs():
    target = node(
        "b",
        input_bindings={
            "record": binding(
                path="data.0", schema={"type": "object", "required": ["id"]}, version="v2"
            )
        },
        params={"original": True},
    )
    plan = plan_for(target, node("a"))
    outputs = {"a": {"data": [{"id": 0, "enabled": False, "text": ""}]}}
    params = bind_inputs(target, outputs, output_versions={"a": "v2"})
    assert params == {"original": True, "record": {"id": 0, "enabled": False, "text": ""}}
    assert evaluate_node_dependencies(
        plan, target, {"a": "completed"}, outputs, output_versions={"a": "v2"}
    ).ready
    params["record"]["id"] = 77
    assert outputs["a"]["data"][0]["id"] == 0 and target.params == {"original": True}
    for versions in ({}, {"a": "v1"}):
        with pytest.raises(DependencyBindingError, match="版本"):
            bind_inputs(target, outputs, output_versions=versions)


@pytest.mark.parametrize(
    "value,schema",
    [
        ("{{a.data[0].alias}}", {"type": "string"}),
        ("prefix {{a.data[0].alias}} suffix", {"type": "string"}),
        ({"nested": ["{{a.data[0].alias}}"]}, {"type": "object"}),
        ([{"nested": "{{a.data[0].alias}}"}], {"type": "array"}),
        ({"_runtime_context": "{{a.data[0].alias}}"}, {"type": "object"}),
    ],
)
def test_bound_template_shaped_data_is_refused_without_reading_another_field(value, schema):
    target = node("b", input_bindings={"record": binding(path="data.0.value", schema=schema)})
    outputs = {"a": {"data": [{"value": value, "alias": "must-not-replace-data"}]}}
    original = copy.deepcopy(outputs)
    with pytest.raises(DependencyBindingError, match="模板形状"):
        bind_inputs(target, outputs)
    verdict = evaluate_node_dependencies(
        plan_for(target, node("a")), target, {"a": "completed"}, outputs
    )
    assert verdict.state == "invalid" and not verdict.ready
    assert outputs == original and target.params == {}


@pytest.mark.parametrize(
    "outputs",
    [{}, {"a": {"data": []}}, {"a": {"data": [{"id": True}]}}, {"a": {"data": [{"id": "1"}]}}],
)
def test_missing_and_incompatible_binding_data_cannot_release_or_coerce(outputs):
    target = node("b", input_bindings={"record_id": binding()})
    verdict = evaluate_node_dependencies(
        plan_for(target, node("a")), target, {"a": "completed"}, outputs
    )
    assert verdict.state == "invalid"
    with pytest.raises(DependencyBindingError):
        bind_inputs(target, outputs)


@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "https://example.invalid/schema"},
        {"$ref": "#"},
        {"type": "array", "unevaluatedItems": {"$ref": "https://example.invalid/schema"}},
        {"type": "array", "unevaluatedItems": {"$dynamicRef": "#"}},
        {"type": "array", "unevaluatedItems": {"type": "string", "pattern": "(a+)+$"}},
        {"type": "not-a-type"},
        {"type": "string", "pattern": "(a+)+$"},
        {},
    ],
)
def test_schema_retrieval_recursion_and_unbounded_regex_are_rejected(schema):
    target = node("b", input_bindings={"record": binding(schema=schema)})
    assert validate_plan_graph(plan_for(target, node("a")))


@pytest.mark.parametrize(
    "field",
    [
        "user_id",
        "tenant_id",
        "run_id",
        "task_id",
        "parent_task_id",
        "parent_run_id",
        "mod_id",
        "_actor_authorization",
    ],
)
def test_data_binding_cannot_replace_host_identity_or_authority(field):
    target = node("b", input_bindings={field: binding()})
    assert validate_plan_graph(plan_for(target, node("a")))
    with pytest.raises(DependencyBindingError, match="授权"):
        bind_inputs(target, {"a": {"data": [{"id": 1}]}})


def test_recovery_recalculates_without_mutating_previously_observed_facts():
    target = node("b", depends_on=["a"])
    plan = plan_for(target, node("a"))
    original = copy.deepcopy(plan)
    assert evaluate_node_dependencies(plan, target, {"a": "failed"}, {}).state == "blocked"
    assert evaluate_node_dependencies(plan, target, {"a": "unknown"}, {}).state == "waiting"
    assert evaluate_node_dependencies(plan, target, {"a": "completed"}, {}).ready
    assert plan == original
    for own in ("running", "dispatched", "unknown"):
        assert (
            evaluate_node_dependencies(plan, target, {"a": "completed", "b": own}, {}).state
            == "waiting"
        )


def test_false_numeric_data_is_distinct_and_missing_evidence_cannot_be_negated():
    target = node("b", condition={"kind": "data", "source": "a", "path": "/value", "equals": 0})
    plan = plan_for(target, node("a"))
    assert evaluate_node_dependencies(plan, target, {"a": "completed"}, {"a": {"value": 0}}).ready
    assert (
        evaluate_node_dependencies(plan, target, {"a": "completed"}, {"a": {"value": False}}).state
        == "blocked"
    )
    target.condition = {"not": target.condition}
    assert evaluate_node_dependencies(plan, target, {"a": "completed"}, {}).state == "waiting"
    assert (
        evaluate_node_dependencies(plan, target, {"a": "completed"}, {"a": {}}).state == "invalid"
    )
