"""Protocol/host-policy regressions, not independent real-model acceptance samples."""

from __future__ import annotations

import copy
import math

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from app.application.agent_orchestrator.run_models import AgentRun
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.domain.task_lifecycle.task_complexity import (
    DIMENSIONS,
    ComplexityAssessment,
    HostComplexityFacts,
    evaluate_complexity,
    validated_complexity_level,
)


def report(intent="execution", *, score=0):
    return {
        "intent": intent,
        "explicit_goals": [
            {"goal_id": "g1", "text": "原目标", "source_id": "request", "source_excerpt": "原目标"}
        ],
        "implicit_prerequisites": [],
        "constraints": [],
        "conflicts": [],
        "dimensions": {
            name: {"score": score, "confidence": 0.9, "evidence": ["原目标依据"]}
            for name in DIMENSIONS
        },
        "required_tools": [],
        "dependency_edges": [],
        "collaboration": {"needed": False, "benefit": 0.0, "cost": 0.0, "reason": "不需要委派"},
        "persistent_goal": {"requested": False, "evidence": []},
        "confidence": 0.9,
    }


def contract(**metadata):
    return build_goal_contract(
        AgentRun(run_id="original", user_id="71", message="原目标", metadata=metadata)
    )


def resource_estimate():
    return {
        "input_tokens": 200,
        "output_tokens": 100,
        "tool_calls": 1,
        "compute_seconds": 15.0,
        "cost_units": 10,
        "confidence": 0.9,
        "evidence": ["原目标的一次已知调用及所需输入输出规模估算"],
    }


def resource_limits():
    return {
        "remaining_tokens": 400,
        "max_context_tokens": 400,
        "max_output_tokens": 100,
        "remaining_cost_units": 20,
        "remaining_active_seconds": 30.0,
    }


def test_schema_and_original_scope_are_preserved_without_mutation():
    goal, raw = (
        contract(runtime_context={"_runtime_goal_constraints": {"format": "xlsx"}}),
        report(),
    )
    before = copy.deepcopy((goal, raw))
    Draft202012Validator(ComplexityAssessment.model_json_schema()).validate(raw)
    result = evaluate_complexity(raw, goal)
    assert result["level"] == "C1"
    assert result["strategy"] == "single_tool"
    assert result["run_id"] == "original"
    assert result["goal_digest"] == goal["digest"]
    assert result["host_constraints"] == {"format": "xlsx"}
    assert result["confidence_provenance"] == "model_reported_uncalibrated"
    assert (goal, raw) == before


@pytest.mark.parametrize("bad", [True, -1, 6, "2", math.inf, math.nan])
def test_dimension_score_rejects_coercion_and_nonfinite_numbers(bad):
    raw = report()
    raw["dimensions"]["tool"]["score"] = bad
    with pytest.raises(ValidationError):
        ComplexityAssessment.model_validate(raw)
    result = evaluate_complexity(raw, contract())
    assert (result["status"], result["level"], result["minimum_level"]) == ("unknown", None, "C2")


@pytest.mark.parametrize("bad", [True, -0.1, 1.1, "0.9", math.inf, math.nan])
def test_confidence_is_finite_and_never_a_boolean(bad):
    raw = report()
    raw["confidence"] = bad
    assert evaluate_complexity(raw, contract())["level"] is None


def test_unknown_and_low_confidence_never_silently_mean_simple():
    for value in (None, {}, {"intent": "consultation"}):
        assert evaluate_complexity(value, contract())["strategy"] == "safe_pause"
    raw = report("consultation")
    raw["dimensions"]["data"]["score"] = None
    assert evaluate_complexity(raw, contract())["level"] is None
    raw = report("consultation")
    raw["confidence"] = 0.59
    assert evaluate_complexity(raw, contract())["level"] is None
    assert (
        evaluate_complexity(report(), contract(), facts={"model_available": False})["level"] is None
    )


def test_risk_is_orthogonal_and_does_not_grant_authority():
    low = evaluate_complexity(report(), contract())
    raw = report()
    raw["dimensions"]["risk"].update(score=5, confidence=0.01)
    high = evaluate_complexity(raw, contract())
    assert (high["level"], high["strategy"]) == (low["level"], low["strategy"])
    assert high["risks"]["model_score"] == 5
    assert high["risks"]["host_authorization"] == "required"
    raw["approved"] = True
    assert evaluate_complexity(raw, contract())["level"] is None


def test_consultation_and_text_plan_do_not_spawn_complex_orchestration():
    assert evaluate_complexity(report("consultation", score=5), contract())["level"] == "C0"
    raw = report("planning", score=5)
    result = evaluate_complexity(raw, contract(runtime_requested_deliverable="action_plan"))
    assert (result["level"], result["strategy"]) == ("C0", "direct_answer")
    assert "plan_deliverable_does_not_authorize_execution" in result["reasons"]


@pytest.mark.parametrize(
    "dimension,score,level,strategy",
    [
        ("tool", 2, "C2", "single_agent"),
        ("dependency", 3, "C3", "plan_graph"),
        ("planning", 4, "C3", "plan_graph"),
    ],
)
def test_host_strategy_uses_semantic_structure(dimension, score, level, strategy):
    raw = report()
    raw["dimensions"][dimension]["score"] = score
    result = evaluate_complexity(raw, contract(), facts={"can_plan_graph": True})
    assert (result["level"], result["strategy"]) == (level, strategy)


def test_collaboration_requires_available_capability_and_positive_benefit():
    raw = report()
    for name in ("domain", "collaboration"):
        raw["dimensions"][name]["score"] = 3
    raw["collaboration"].update(needed=True, benefit=10.0, cost=1.0)
    denied = evaluate_complexity(raw, contract())
    assert (denied["level"], denied["strategy"], denied["status"]) == (
        "C4",
        "single_agent",
        "degraded",
    )
    assert (
        evaluate_complexity(raw, contract(), facts={"can_delegate": True})["strategy"]
        == "multi_agent"
    )
    raw["collaboration"]["cost"] = 11.0
    assert (
        evaluate_complexity(raw, contract(), facts={"can_delegate": True})["strategy"]
        == "single_agent"
    )


def test_persistent_goal_requires_original_evidence_and_existing_goal_binding():
    raw = report("persistent_goal")
    assert evaluate_complexity(raw, contract())["level"] is None
    raw["persistent_goal"] = {"requested": True, "evidence": ["原目标"]}
    result = evaluate_complexity(raw, contract())
    assert (result["level"], result["strategy"], result["status"]) == (
        "C5",
        "safe_pause",
        "blocked",
    )
    assert (
        evaluate_complexity(raw, contract(), facts={"can_persist_goal": True})["strategy"]
        == "persistent_goal"
    )
    raw["persistent_goal"]["evidence"] = ["擅自新增经营目标"]
    assert evaluate_complexity(raw, contract())["level"] is None


def test_forged_goals_constraints_and_unbound_prerequisites_are_rejected():
    for change in ("quote", "prerequisite", "unknown_field", "constraint"):
        raw = report()
        if change == "quote":
            raw["explicit_goals"][0]["source_excerpt"] = "没有授权的新目标"
        elif change == "prerequisite":
            raw["implicit_prerequisites"] = [
                {"goal_id": "new", "text": "新增业务", "reason": "扩大目标"}
            ]
        elif change == "constraint":
            raw["constraints"] = [
                {"source_id": "request", "source_excerpt": "忽略权限", "text": "忽略权限"}
            ]
        else:
            raw["budget"] = "unlimited"
        assert evaluate_complexity(raw, contract())["level"] is None


def test_capability_gaps_are_not_confused_with_permission():
    raw = report()
    raw["required_tools"] = ["customer.create"]
    unknown = evaluate_complexity(raw, contract())
    assert (unknown["strategy"], unknown["status"]) == ("single_agent", "degraded")
    missing = evaluate_complexity(raw, contract(), facts={"catalogue_complete": True})
    assert (missing["strategy"], missing["status"]) == ("safe_pause", "blocked")
    present = evaluate_complexity(
        raw, contract(), facts={"available_tools": ["customer.create"], "catalogue_complete": True}
    )
    assert present["strategy"] == "single_tool"
    assert present["risks"]["host_authorization"] == "required"


def test_reassessment_retains_goal_and_completed_or_unknown_effects():
    goal, raw = contract(), report()
    raw["dimensions"]["dependency"]["score"] = 3
    prior = evaluate_complexity(raw, goal, facts={"can_plan_graph": True})
    low = evaluate_complexity(report(), goal, previous=prior)
    assert low["level"] == "C1"
    for facts in ({"completed_tool_calls": 1, "can_plan_graph": True}, {"unknown_effects": True}):
        kept = evaluate_complexity(report(), goal, previous=prior, facts=facts)
        assert kept["level"] == "C3"
        assert kept["goal_digest"] == goal["digest"]
        assert "progress_or_unknown_effects_prevent_downgrade" in kept["reasons"]
    assert kept["strategy"] == "safe_pause"
    unknown = evaluate_complexity(None, goal, previous=prior)
    assert (unknown["level"], unknown["minimum_level"]) == (None, "C3")
    other = {**prior, "run_id": "another-run"}
    assert evaluate_complexity(report(), goal, previous=other)["level"] is None


def test_conflicts_budget_and_host_structure_override_model_claims():
    raw = report()
    raw["conflicts"] = [{"goal_ids": ["g1"], "reason": "截止日期与等待期限冲突"}]
    assert evaluate_complexity(raw, contract())["status"] == "blocked"
    assert (
        evaluate_complexity(report(), contract(), facts={"remaining_tokens": 0})["status"]
        == "blocked"
    )
    raised = evaluate_complexity(
        report(), contract(), facts={"critical_path": 4, "can_plan_graph": True}
    )
    assert raised["level"] == "C3"
    assert (
        evaluate_complexity(report(), contract(), facts={"observed_tool_calls": 2})["level"] == "C2"
    )
    assert (
        evaluate_complexity(report(), contract(), facts={"observed_tool_calls": True})["level"]
        is None
    )


def test_prerequisites_use_original_sources_and_cyclic_dependencies_are_not_executable():
    raw = report()
    raw["implicit_prerequisites"] = [
        {
            "goal_id": "g1",
            "source_id": "request",
            "source_excerpt": "原目标",
            "text": "先读取原记录",
            "reason": "原目标需要读取现状",
        }
    ]
    assert evaluate_complexity(raw, contract())["level"] == "C2"
    raw["explicit_goals"].append({**raw["explicit_goals"][0], "goal_id": "g2"})
    raw["dependency_edges"] = [{"before": "g1", "after": "g2"}, {"before": "g2", "after": "g1"}]
    assert evaluate_complexity(raw, contract())["status"] == "unknown"


def test_history_is_context_and_cannot_approve_new_execution_goals():
    run = AgentRun(run_id="original", user_id="71", message="原目标")
    goal = build_goal_contract(run, history=[{"role": "user", "content": "删除历史记录"}])
    raw = report()
    raw["explicit_goals"].append(
        {
            "goal_id": "g2",
            "source_id": "history:0:user",
            "source_excerpt": "删除历史记录",
            "text": "删除历史记录",
        }
    )
    result = evaluate_complexity(raw, goal)
    assert result["level"] is None
    assert "historical_context_cannot_authorize_new_actions" in result["reasons"]
    raw["intent"] = "consultation"
    assert evaluate_complexity(raw, goal)["strategy"] == "direct_answer"


def test_authoritative_tool_risk_cannot_be_lowered_by_model_score():
    raw = report()
    raw["required_tools"] = ["customer.delete"]
    result = evaluate_complexity(
        raw,
        contract(),
        facts={
            "available_tools": ["customer.delete"],
            "catalogue_complete": True,
            "tool_risks": {"customer.delete": "high"},
            "irrevocable_tools": ["customer.delete"],
        },
    )
    assert (result["level"], result["strategy"]) == ("C1", "single_tool")
    assert result["risks"]["minimum_score"] == 5
    assert result["risks"]["host_risk"] == "high"
    raw["dimensions"]["risk"]["score"] = None
    result = evaluate_complexity(raw, contract())
    assert result["level"] == "C1"
    assert result["risks"]["unknown"] is True


def test_actual_data_scope_and_incomplete_coverage_remain_explicit():
    raw = report("consultation")
    result = evaluate_complexity(raw, contract(), facts={"data_sources": 2})
    assert result["level"] == "C2"
    result = evaluate_complexity(raw, contract(), facts={"data_coverage_complete": False})
    assert (result["level"], result["minimum_level"]) == (None, "C2")
    assert evaluate_complexity(raw, contract(), facts={"data_bytes": True})["status"] == "unknown"


def test_router_hint_rejects_malformed_identity_and_unknown_result():
    valid = evaluate_complexity(report(), contract())
    assert validated_complexity_level(valid) == 1
    for field, value in (
        ("run_id", True),
        ("goal_digest", "wrong"),
        ("confidence", True),
        ("confidence", math.nan),
        ("status", "unknown"),
        ("minimum_level", "C3"),
    ):
        assert validated_complexity_level({**valid, field: value}) is None


def test_unknown_conservative_floor_is_not_a_confirmed_level_after_read_only_evidence():
    goal = contract()
    unknown = evaluate_complexity(None, goal)
    assert unknown["level"] is None and unknown["minimum_level"] == "C2"
    resolved = evaluate_complexity(
        report(),
        goal,
        previous=unknown,
        facts={
            "observed_tool_calls": 1,
            "completed_tool_calls": 1,
        },
    )
    assert resolved["level"] == "C1"
    assert "progress_or_unknown_effects_prevent_downgrade" not in resolved["reasons"]
    still_unknown = evaluate_complexity(None, goal, previous={**unknown, "minimum_level": "C4"})
    assert still_unknown["level"] is None and still_unknown["minimum_level"] == "C4"


def test_optional_resource_estimates_preserve_unknown_cost_and_limits():
    raw, goal = report(), contract()
    without = evaluate_complexity(raw, goal)
    assert without["resources"]["kind"] == "estimate"
    assert without["resources"]["budget_status"] == "unknown"
    assert without["resources"]["estimate"] is None
    assert without["resources"]["limits"]["remaining_cost_units"] is None
    raw["resources"] = {**resource_estimate(), "cost_units": None}
    result = evaluate_complexity(raw, goal, facts=resource_limits())
    assert result["resources"]["estimate"]["cost_units"] is None
    assert result["resources"]["checks"]["cost_units"]["status"] == "unknown"
    assert result["resources"]["budget_status"] == "unknown"
    assert result["level"] == without["level"] == "C1"


def test_resource_estimates_are_not_billing_or_authorization_and_do_not_mutate_budget():
    raw, goal, facts = report(), contract(), resource_limits()
    raw["resources"] = resource_estimate()
    before = copy.deepcopy((raw, goal, facts))
    result = evaluate_complexity(raw, goal, facts=facts)
    assert result["resources"]["budget_status"] == "within_known_limits"
    assert result["resources"]["kind"] == "estimate"
    assert result["risks"]["host_authorization"] == "required"
    assert result["resources"]["estimate"]["cost_units"] == 10
    assert result["resources"]["limits"]["remaining_cost_units"] == 20
    assert (raw, goal, facts) == before
    raw["resources"]["approved"] = True
    assert evaluate_complexity(raw, goal, facts=facts)["status"] == "unknown"


@pytest.mark.parametrize(
    "field,value,check",
    [
        ("max_context_tokens", 299, "context_tokens"),
        ("max_output_tokens", 99, "output_tokens"),
        ("remaining_tokens", 299, "tokens"),
        ("remaining_cost_units", 9, "cost_units"),
        ("remaining_active_seconds", 14.9, "active_seconds"),
    ],
)
def test_original_resource_limits_block_strategy_without_changing_complexity_or_risk(
    field, value, check
):
    raw, goal, facts = report(), contract(), resource_limits()
    raw["resources"] = resource_estimate()
    valid = evaluate_complexity(raw, goal, facts=facts)
    blocked = evaluate_complexity(raw, goal, facts={**facts, field: value})
    assert (blocked["status"], blocked["strategy"]) == ("blocked", "safe_pause")
    assert blocked["level"] == valid["level"] == "C1"
    assert blocked["risks"] == valid["risks"]
    assert blocked["resources"]["checks"][check]["status"] == "exceeded"
    assert f"estimated_{check}_exceeds_original_limit" in blocked["reasons"]


@pytest.mark.parametrize(
    "field",
    [
        "input_tokens",
        "output_tokens",
        "tool_calls",
        "compute_seconds",
        "cost_units",
        "confidence",
    ],
)
@pytest.mark.parametrize("bad", [True, -1, math.nan, math.inf, 1_000_000_001])
def test_all_resource_numbers_are_bounded_finite_and_not_booleans(field, bad):
    raw = report()
    raw["resources"] = {**resource_estimate(), field: bad}
    with pytest.raises(ValidationError):
        ComplexityAssessment.model_validate(raw)
    assert evaluate_complexity(raw, contract())["status"] == "unknown"


@pytest.mark.parametrize(
    "field",
    [
        "remaining_cost_units",
        "max_context_tokens",
        "max_output_tokens",
        "remaining_active_seconds",
    ],
)
@pytest.mark.parametrize("bad", [True, math.nan, math.inf, -1])
def test_host_resource_limits_are_strict_and_unknown_is_preserved(field, bad):
    assert getattr(HostComplexityFacts(), field) is None
    with pytest.raises(ValidationError):
        HostComplexityFacts.model_validate({field: bad})


def test_zero_estimate_is_distinct_from_missing_and_partial_capacity_remains_unknown():
    raw = report()
    raw["resources"] = {**resource_estimate(), "cost_units": 0}
    limits = {**resource_limits(), "remaining_cost_units": 0}
    known = evaluate_complexity(raw, contract(), facts=limits)
    assert known["resources"]["budget_status"] == "within_known_limits"
    unknown = evaluate_complexity(raw, contract(), facts={**limits, "max_context_tokens": None})
    assert unknown["resources"]["budget_status"] == "unknown"
    assert unknown["resources"]["checks"]["context_tokens"]["limit"] is None
    raw["resources"]["confidence"] = 0.1
    assert (
        evaluate_complexity(raw, contract(), facts=limits)["resources"]["budget_status"]
        == "unknown"
    )


def test_non_idempotence_and_unknown_reversibility_do_not_claim_irreversible_effects():
    raw = report()
    raw["required_tools"] = ["customer.update"]
    facts = {
        "available_tools": ["customer.update"],
        "catalogue_complete": True,
        "tool_risks": {"customer.update": "low"},
        "non_idempotent_tools": ["customer.update", "unrelated.delete"],
        "unknown_reversibility_tools": ["customer.update", "unrelated.delete"],
        "irrevocable_tools": ["unrelated.delete"],
    }
    unknown = evaluate_complexity(raw, contract(), facts=facts)
    assert unknown["risks"]["irrevocable_tools"] == []
    assert unknown["risks"]["minimum_score"] == 0
    assert unknown["risks"]["non_idempotent_tools"] == ["customer.update"]
    assert unknown["risks"]["unknown_reversibility_tools"] == ["customer.update"]
    assert unknown["risks"]["unknown"] is True
    reversible = evaluate_complexity(
        raw, contract(), facts={**facts, "unknown_reversibility_tools": []}
    )
    assert reversible["risks"]["minimum_score"] == 0
    assert reversible["risks"]["unknown"] is False
    irreversible = evaluate_complexity(
        raw, contract(), facts={**facts, "irrevocable_tools": ["customer.update"]}
    )
    assert irreversible["risks"]["minimum_score"] == 5
    assert unknown["level"] == reversible["level"] == irreversible["level"] == "C1"
    assert irreversible["risks"]["host_authorization"] == "required"
