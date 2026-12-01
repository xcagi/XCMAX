"""Host evidence, uncertainty and exact finite-model scheduling remain separate."""

from __future__ import annotations

import builtins
import copy
import itertools
import json
import random
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.domain.task_lifecycle.plan_selection import (
    WEIGHTS,
    CandidateEvaluation,
    CandidatePlan,
    CandidateSet,
    ScheduleNode,
    SelectionPolicy,
    Signal,
    score_candidate,
    select_candidates,
    selection_digest,
    simulate_scenarios,
)


def _candidate(identity, **changes):
    return CandidatePlan(
        candidate_id=identity,
        strategy="recovery",
        revision={"base_version": 0, "nodes": [{"node_id": identity}]},
        schema_digests={identity: "a" * 64},
        **changes,
    )


def _set(*identities):
    return CandidateSet(context_digest="b" * 64, candidates=[_candidate(key) for key in identities])


def _evaluation(identity, value=0.8, **changes):
    data = {
        "candidate_id": identity,
        "fingerprint": selection_digest(identity),
        "constraint_status": "FEASIBLE",
        "signals": {
            key: Signal(value=value, source="measured", confidence=1.0, evidence_digest="c" * 64)
            for key in WEIGHTS
        },
        "cost_units": 4,
        "duration_ms": 10,
    }
    data.update(changes)
    return CandidateEvaluation(**data)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data.update(selected_candidate_id="cheat"),
        lambda data: data["candidates"][0].update(host_score=1.0),
        lambda data: data["candidates"][0]["predictions"].update(
            quality={"value": 1.0, "source": "measured"}
        ),
        lambda data: data["candidates"][0]["schema_digests"].update(a="bad"),
        lambda data: data["candidates"].append(data["candidates"][0]),
        lambda data: data["candidates"][0]["revision"].update(value=float("nan")),
    ],
)
def test_candidate_wire_cannot_supply_host_authority_or_noncanonical_values(mutate):
    data = _set("a").model_dump(mode="json")
    mutate(data)
    with pytest.raises((ValueError, ValidationError)):
        CandidateSet.model_validate(data)


def test_exact_set_identity_and_complete_weight_contract_are_bound():
    with pytest.raises(ValidationError):
        SelectionPolicy(weights={"quality": 1.0})
    result = select_candidates(_set("a", "b"), [_evaluation("a")])
    assert result["status"] == "MODEL_INVALID"
    assert result["selected_candidate_id"] is None
    assert (
        select_candidates(
            _set("a"), [_evaluation("a")], SelectionPolicy(current_candidate_id="missing")
        )["status"]
        == "MODEL_INVALID"
    )


def test_unknown_values_keep_full_uncertainty_and_are_never_renormalized():
    row = _evaluation(
        "a",
        signals={
            "quality": Signal(
                value=1.0, source="independent_review", confidence=1.0, evidence_digest="c" * 64
            )
        },
    )
    score = score_candidate(row, SelectionPolicy())
    assert score["lower"] == 0.25 and score["upper"] == 1.0
    assert score["point"] is None and score["confidence"] == 0.25
    assert len(score["unknown_dimensions"]) == 8
    result = select_candidates(_set("a"), [row])
    assert result["status"] == "UNKNOWN" and result["selected_candidate_id"] is None
    with pytest.raises(ValidationError):
        Signal(value=0.9, source="unknown", confidence=1.0)
    with pytest.raises(ValidationError):
        Signal(value=0.9, source="measured", confidence=1.0)


def test_high_predicted_utility_cannot_override_host_rejection_or_budget():
    candidates = _set("unsafe", "costly", "valid")
    rows = [
        _evaluation(
            "unsafe", 1.0, constraint_status="INFEASIBLE", rejection_reasons=["permission_denied"]
        ),
        _evaluation("costly", 0.95, cost_units=40),
        _evaluation("valid", 0.6),
    ]
    result = select_candidates(candidates, rows, SelectionPolicy(budget_units=10))
    assert result["selected_candidate_id"] == "valid"
    assert result["rejected"]["unsafe"] == ["permission_denied", "hard_constraints_infeasible"]
    assert result["rejected"]["costly"] == ["budget_exceeded"]
    assert result["execution_authorized"] is False and result["verified"] is False


def test_unknown_constraint_cannot_be_promoted_by_known_scores():
    result = select_candidates(_set("a"), [_evaluation("a", 1.0, constraint_status="UNKNOWN")])
    assert result["status"] == "UNKNOWN"
    assert result["selected_candidate_id"] is None


def test_fixed_candidate_order_does_not_change_ties_or_pareto_front():
    candidates, rows = (
        _set("z", "b", "a"),
        [_evaluation("z", 0.3), _evaluation("b"), _evaluation("a")],
    )
    before = select_candidates(candidates, rows)
    after = select_candidates(
        CandidateSet(
            context_digest=candidates.context_digest,
            candidates=list(reversed(candidates.candidates)),
        ),
        list(reversed(rows)),
    )
    assert before["selected_candidate_id"] == after["selected_candidate_id"] == "a"
    assert before["pareto_candidate_ids"] == ["a", "b"]
    assert before["status"] == "OPTIMAL"
    assert before["optimality_scope"] == "frozen_candidate_set_and_explicit_lower_bound_objective"


def test_duplicate_structures_are_reported_with_original_fingerprint():
    rows = [_evaluation("a"), _evaluation("b", fingerprint=selection_digest("a"))]
    result = select_candidates(_set("a", "b"), rows)
    assert result["rejected"]["b"] == ["duplicate_of:a"]
    assert result["selected_candidate_id"] == "a"


def test_evaluation_and_candidate_mutations_change_frozen_input_identity():
    candidates, rows = _set("a"), [_evaluation("a")]
    first = select_candidates(candidates, rows)
    changed = select_candidates(candidates, [_evaluation("a", cost_units=5)])
    assert first["input_digest"] != changed["input_digest"]
    assert first["candidate_set_digest"] == changed["candidate_set_digest"]
    data = candidates.model_dump(mode="json")
    data["candidates"][0]["revision"]["nodes"][0]["node_id"] = "changed"
    assert (
        first["candidate_set_digest"]
        != select_candidates(CandidateSet.model_validate(data), rows)["candidate_set_digest"]
    )


def test_switch_requires_robust_gain_above_all_explicit_costs():
    candidates = _set("current", "next")
    rows = [_evaluation("current", 0.7), _evaluation("next", 0.8)]
    denied = select_candidates(
        candidates,
        rows,
        SelectionPolicy(current_candidate_id="current", switch_cost=0.05, switch_margin=0.05),
    )
    assert denied["selected_candidate_id"] is None
    assert denied["continue_candidate_id"] == "current"
    allowed = select_candidates(
        candidates,
        rows,
        SelectionPolicy(current_candidate_id="current", switch_cost=0.02, switch_margin=0.02),
    )
    assert allowed["selected_candidate_id"] == "next"


def test_resource_schedule_uses_real_solver_and_rechecks_exclusivity():
    pytest.importorskip("ortools")
    nodes = [
        ScheduleNode(node_id="read", duration_ms=3, resources={"worker": 1}),
        ScheduleNode(node_id="build", duration_ms=4, resources={"worker": 1}),
        ScheduleNode(
            node_id="verify", duration_ms=2, depends_on=["read", "build"], resources={"worker": 1}
        ),
    ]
    rows = [_evaluation("a", schedule_nodes=nodes, resource_capacities={"worker": 1})]
    result = select_candidates(_set("a"), rows, SelectionPolicy(deadline_ms=9))
    assert result["solver"] == "ortools_cp_sat" and result["status"] == "OPTIMAL"
    schedule = result["schedule"]
    assert schedule["verify"][0] >= max(schedule["read"][1], schedule["build"][1])
    assert (
        schedule["read"][1] <= schedule["build"][0] or schedule["build"][1] <= schedule["read"][0]
    )
    assert max(interval[1] for interval in schedule.values()) == 9
    denied = select_candidates(_set("a"), rows, SelectionPolicy(deadline_ms=8))
    assert denied["status"] == "INFEASIBLE" and denied["selected_candidate_id"] is None


def test_dominated_candidate_is_not_removed_before_resource_feasibility():
    pytest.importorskip("ortools")
    rows = [
        _evaluation(
            "high",
            0.9,
            schedule_nodes=[ScheduleNode(node_id="x", duration_ms=20, resources={"r": 1})],
            resource_capacities={"r": 1},
        ),
        _evaluation("low", 0.6, duration_ms=4),
    ]
    result = select_candidates(_set("high", "low"), rows, SelectionPolicy(deadline_ms=10))
    assert result["pareto_candidate_ids"] == ["high"]
    assert result["selected_candidate_id"] == "low"


def test_missing_solver_or_forced_enumeration_never_fabricates_a_schedule(monkeypatch):
    row = _evaluation("a", schedule_nodes=[ScheduleNode(node_id="n", duration_ms=1)])
    actual_import = builtins.__import__

    def absent(name, *args, **kwargs):
        if name.startswith("ortools"):
            raise ImportError("not installed")
        return actual_import(name, *args, **kwargs)

    import sys

    for module_name in list(sys.modules):
        if module_name == "ortools" or module_name.startswith("ortools."):
            monkeypatch.setitem(sys.modules, module_name, None)
    monkeypatch.setitem(sys.modules, "ortools", None)
    monkeypatch.setitem(sys.modules, "ortools.sat.python.cp_model", None)
    monkeypatch.setattr(builtins, "__import__", absent)
    result = select_candidates(_set("a"), [row])
    assert result["status"] == "UNKNOWN" and result["reason"] == "ortools_unavailable"
    result = select_candidates(_set("a"), [row], SelectionPolicy(solver="enumeration"))
    assert (
        result["selected_candidate_id"] is None and result["reason"] == "constraint_solver_required"
    )


@pytest.mark.parametrize(
    "nodes,capacities,reason",
    [
        (
            [
                ScheduleNode(node_id="a", duration_ms=1, depends_on=["b"]),
                ScheduleNode(node_id="b", duration_ms=1, depends_on=["a"]),
            ],
            {},
            "cyclic schedule",
        ),
        (
            [ScheduleNode(node_id="a", duration_ms=1, depends_on=["missing"])],
            {},
            "dangling schedule dependency",
        ),
        (
            [ScheduleNode(node_id="a", duration_ms=1, resources={"r": 1})],
            {},
            "resource capacity is unknown",
        ),
    ],
)
def test_invalid_schedule_never_reaches_solver(nodes, capacities, reason):
    result = select_candidates(
        _set("a"), [_evaluation("a", schedule_nodes=nodes, resource_capacities=capacities)]
    )
    assert result["selected_candidate_id"] is None
    assert reason in result["rejected"]["a"]
    if reason == "resource capacity is unknown":
        assert result["status"] == "UNKNOWN"


def _brute_completion(nodes):
    best = 10_000
    for order in itertools.permutations(nodes):
        end, clock = {}, 0
        for node in order:
            if any(parent not in end for parent in node.depends_on):
                break
            clock = (
                max(
                    clock,
                    node.release_ms,
                    max((end[parent] for parent in node.depends_on), default=0),
                )
                + node.duration_ms
            )
            end[node.node_id] = clock
        else:
            best = min(best, clock)
    return best


def test_cp_sat_small_models_match_independent_exhaustive_oracle():
    pytest.importorskip("ortools")
    rng = random.Random(718)
    for _ in range(12):
        rows = []
        for candidate in range(3):
            nodes = [
                ScheduleNode(
                    node_id=str(i),
                    duration_ms=rng.randint(1, 4),
                    release_ms=rng.randint(0, 4),
                    depends_on=[str(j) for j in range(i) if rng.random() < 0.3],
                    resources={"r": 1},
                )
                for i in range(4)
            ]
            rows.append(
                _evaluation(
                    str(candidate),
                    (candidate + 1) / 4,
                    schedule_nodes=nodes,
                    resource_capacities={"r": 1},
                )
            )
        deadline = rng.randint(6, 15)
        feasible = [row for row in rows if _brute_completion(row.schedule_nodes) <= deadline]
        expected = (
            max(feasible, key=lambda row: row.candidate_id).candidate_id if feasible else None
        )
        result = select_candidates(_set("0", "1", "2"), rows, SelectionPolicy(deadline_ms=deadline))
        assert result["selected_candidate_id"] == expected
        assert result["status"] == ("OPTIMAL" if feasible else "INFEASIBLE")


def test_counterfactual_stress_is_explicitly_simulated_and_cannot_mutate_evidence():
    rows, candidates = (
        [_evaluation("a", 0.9, cost_units=5), _evaluation("b", 0.7, cost_units=2)],
        _set("a", "b"),
    )
    before = selection_digest([row.model_dump(mode="json") for row in rows])
    scenarios = [
        {"name": "cost_doubles", "cost_multiplier": 2.0},
        {"name": "a_fails", "failed_candidates": ["a"]},
    ]
    results = simulate_scenarios(candidates, rows, SelectionPolicy(budget_units=8), scenarios)
    assert all(
        row["source"] == "simulation" and row["observed_business_outcome"] is False
        for row in results
    )
    assert all(row["result"]["selected_candidate_id"] == "b" for row in results)
    assert before == selection_digest([row.model_dump(mode="json") for row in rows])
    with pytest.raises(ValueError):
        simulate_scenarios(
            candidates, rows, SelectionPolicy(), [{"name": "bad", "cost_multiplier": float("nan")}]
        )


def test_flat_selection_history_restores_original_digests_and_rejects_rewrites():
    from app.infrastructure.xiaox.plan_selection import _record_valid

    history = []
    for number in range(1, 5):
        record = {
            "round": number,
            "decision_id": selection_digest(number),
            "origins": {"a": {"revision_digest": selection_digest({"revision": number})}},
            "history": copy.deepcopy(history),
        }
        record["record_digest"] = selection_digest(record)
        assert _record_valid(record)
        history.append(
            {key: copy.deepcopy(value) for key, value in record.items() if key != "history"}
        )
    # Stored history is deliberately flat; its original digest covers the
    # complete record, including all preceding rounds at its original time.
    prior = record["history"][1]
    assert prior["record_digest"] != selection_digest(
        {key: value for key, value in prior.items() if key != "record_digest"}
    )
    for variant in ("source_changed", "flat_digest_rewritten", "reordered", "too_many"):
        changed = copy.deepcopy(record)
        if variant == "source_changed":
            changed["history"][0]["origins"]["a"]["revision_digest"] = "f" * 64
        elif variant == "flat_digest_rewritten":
            prior = changed["history"][1]
            prior["decision_id"] = "f" * 64
            prior["record_digest"] = selection_digest(
                {key: value for key, value in prior.items() if key != "record_digest"}
            )
        elif variant == "reordered":
            changed["history"][0], changed["history"][1] = (
                changed["history"][1],
                changed["history"][0],
            )
        else:
            changed["history"].append(copy.deepcopy(history[-1]))
        changed["record_digest"] = selection_digest(
            {key: value for key, value in changed.items() if key != "record_digest"}
        )
        assert not _record_valid(changed), variant


def test_real_host_policy_file_round_trip_and_change_block_frozen_activation(tmp_path, monkeypatch):
    from app.domain.neuro.cognition.plan_constraints import (
        SoftConstraints,
        load_soft_constraints,
        save_soft_constraints,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from app.infrastructure.xiaox.plan_selection import _current_policy, _policy

    path = tmp_path / "soft_constraints.json"
    monkeypatch.setenv("XCAGI_SOFT_CONSTRAINTS_PATH", str(path))
    configured = SelectionPolicy(minimum_confidence=0.65, switch_cost=0.03, switch_margin=0.04)
    constraints = SoftConstraints(w_latency=0.31, plan_selection=configured.model_dump(mode="json"))
    assert save_soft_constraints(constraints) == path
    loaded = load_soft_constraints()
    assert loaded.plan_selection == configured.model_dump(mode="json")
    assert loaded.w_latency == 0.31
    assert json.loads(path.read_text(encoding="utf-8"))["plan_selection"] == loaded.plan_selection
    parent = SimpleNamespace(
        run_id="parent",
        metadata={
            "ai_cost_budget_units": 100,
            "ai_cost_units_total": 10,
            "reserved_cost_units": 20,
        },
    )
    binding = SimpleNamespace(
        run=parent,
        run_id=parent.run_id,
        metadata={"verification_budget": {"model_calls": 1, "per_call_cost_units": 7}},
    )
    child = SimpleNamespace(
        run_id="child",
        metadata={
            "ai_cost_budget_units": 70,
            "ai_cost_units_total": 5,
            "xiaox_runtime": {"verification_budget": {"model_calls": 1, "per_call_cost_units": 3}},
        },
    )
    frozen = _policy(binding, child)
    assert frozen.budget_units == 62  # Original child ceiling minus spend and final review reserve.
    assert frozen.weights == configured.weights and frozen.minimum_confidence == 0.65
    record = {
        "policy": frozen.model_dump(mode="json"),
        "selected_candidate_id": "a",
        "evaluations": [_evaluation("a").model_dump(mode="json")],
    }
    _current_policy(record, binding, child)
    changed_weights = {**WEIGHTS, "quality": 0.20, "risk": 0.20}
    loaded.plan_selection["weights"] = changed_weights
    save_soft_constraints(loaded)
    assert _policy(binding, child).weights == changed_weights
    with pytest.raises(XiaoxBindingError) as denied:
        _current_policy(record, binding, child)
    assert denied.value.code == "selection_policy_changed"
    assert record["policy"]["weights"] == configured.weights
    # A corrupt host policy must block; silently restoring defaults would
    # change the objective and falsely allow a stale selection to activate.
    path.write_text('{"plan_selection":{"weights":{"quality":1.0}}}', encoding="utf-8")
    with pytest.raises(ValidationError):
        load_soft_constraints()


@pytest.fixture
def selection_sql(tmp_path):
    from tests.test_application.test_plan_revision_storage import sql

    yield from sql.__wrapped__(tmp_path)


def _freeze_selection_for_storage(repository, run, *, settle=True):
    from app.infrastructure.xiaox.plan_selection import _freeze
    from tests.test_application.test_plan_revision_storage import _proposal

    proposal, policy = _proposal(run), SelectionPolicy()
    candidates = CandidateSet(
        context_digest=selection_digest(run.to_dict()),
        candidates=[
            CandidatePlan(
                candidate_id="selected",
                strategy="recovery",
                revision=proposal.model_dump(mode="json"),
                schema_digests={node.node_id: "a" * 64 for node in proposal.nodes},
            )
        ],
    )
    old = run.metadata.get("plan_selection")
    history = (
        [
            *old["history"],
            {key: copy.deepcopy(value) for key, value in old.items() if key != "history"},
        ]
        if old
        else []
    )
    record = {
        "schema": "plan_selection.v1",
        "phase": "evaluating",
        "round": len(history) + 1,
        "history": history,
        "context_digest": candidates.context_digest,
        "candidate_set_digest": selection_digest(candidates.model_dump(mode="json")),
        "candidate_set": candidates.model_dump(mode="json"),
        "policy": policy.model_dump(mode="json"),
        "plan_version": proposal.base_version,
        "created_at": run.updated_at,
        "selected_candidate_id": None,
        "activated_version": None,
        "decision": {
            "status": "UNKNOWN",
            "reason": "evaluation_in_progress",
            "selected_candidate_id": None,
        },
    }
    record["decision_id"] = selection_digest(
        {
            "run_id": run.run_id,
            **{
                key: record[key]
                for key in ("context_digest", "candidate_set_digest", "round", "policy")
            },
        }
    )
    record["record_digest"] = selection_digest(record)
    bridge = SimpleNamespace(store=SimpleNamespace(repository=repository))
    current = _freeze(bridge, run, record)
    if not settle:
        return current
    evaluation = _evaluation("selected")
    record.update(
        phase="evaluated",
        selected_candidate_id="selected",
        selected_revision_digest=selection_digest(proposal.model_dump(mode="json")),
        evaluations=[evaluation.model_dump(mode="json")],
        decision=select_candidates(candidates, [evaluation], policy),
    )
    record.pop("record_digest")
    record["record_digest"] = selection_digest(record)
    return _freeze(bridge, current, record)


@pytest.mark.parametrize("mutation", ["missing", "rewritten"])
def test_selection_sql_ordinary_save_preserves_same_version_record_and_events(
    selection_sql, mutation
):
    from tests.test_application.test_plan_revision_storage import _failed_run

    repository, _queue, _factory = selection_sql
    original = _failed_run(repository)
    evaluated = _freeze_selection_for_storage(repository, original)
    expected = copy.deepcopy(evaluated.metadata["plan_selection"])
    events = [
        event.to_dict()
        for event in evaluated.events
        if event.event_type == "plan.candidates.evaluated"
    ]
    stale = copy.deepcopy(original if mutation == "missing" else evaluated)
    if mutation == "rewritten":
        stale.metadata["plan_selection"]["decision"]["selected_candidate_id"] = "forged"
        stale.metadata["plan_selection"]["record_digest"] = selection_digest(
            {
                key: value
                for key, value in stale.metadata["plan_selection"].items()
                if key != "record_digest"
            }
        )
        for event in stale.events:
            if event.event_type == "plan.candidates.evaluated":
                event.data["selected_candidate_id"] = "forged"
    repository.save(stale)
    saved = repository.get(original.run_id)
    assert saved.metadata["plan_selection"] == expected
    assert [
        event.to_dict() for event in saved.events if event.event_type == "plan.candidates.evaluated"
    ] == events
    assert saved.metadata["plan_revision"]["version"] == 0
    assert saved.tool_calls[0].to_dict() == original.tool_calls[0].to_dict()


@pytest.mark.parametrize(
    "mutation", ["missing", "settled_rewrite", "event_rewrite", "fake_activation"]
)
def test_selection_sql_cas_cannot_erase_or_rewrite_frozen_evidence(selection_sql, mutation):
    from tests.test_application.test_plan_revision_storage import _failed_run

    repository, _queue, _factory = selection_sql
    evaluated = _freeze_selection_for_storage(repository, _failed_run(repository))
    changed = copy.deepcopy(evaluated)
    if mutation == "missing":
        changed.metadata.pop("plan_selection")
    elif mutation == "event_rewrite":
        changed.events[-1].data["selected_candidate_id"] = "forged"
    else:
        record = changed.metadata["plan_selection"]
        if mutation == "settled_rewrite":
            record["decision"]["selected_candidate_id"] = "forged"
        else:
            record["activated_version"] = 1
        record.pop("record_digest")
        record["record_digest"] = selection_digest(record)
    with pytest.raises(ValueError, match="selection"):
        repository.save_if_unchanged(changed, evaluated)
    assert repository.get(evaluated.run_id).to_dict() == evaluated.to_dict()


def test_selection_sql_original_cas_rounds_and_revision_publication_remain_valid(selection_sql):
    from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
    from app.infrastructure.xiaox.plan_selection import _record_valid
    from tests.test_application.test_plan_revision_storage import _failed_run, _proposal

    repository, _queue, _factory = selection_sql
    first = _freeze_selection_for_storage(repository, _failed_run(repository))
    second = _freeze_selection_for_storage(repository, first)
    record = second.metadata["plan_selection"]
    assert record["round"] == 2 and _record_valid(record)
    assert (
        record["history"][0]["record_digest"] == first.metadata["plan_selection"]["record_digest"]
    )
    candidate = prepare_plan_revision(second, _proposal(second), selection_id=record["decision_id"])
    assert repository.commit_plan_revision(candidate, second)
    activated = repository.get(second.run_id)
    assert activated.metadata["plan_revision"]["version"] == 1
    assert activated.metadata["plan_selection"]["activated_version"] == 1
    assert _record_valid(activated.metadata["plan_selection"])
    activated.status = "failed"
    activated.error = "A later original execution requires another candidate evaluation"
    stopped = repository.save(activated)
    pending = _freeze_selection_for_storage(repository, stopped, settle=False)
    assert pending.metadata["plan_selection"]["round"] == 3
    assert pending.metadata["plan_selection"]["plan_version"] == 1
    assert pending.metadata["plan_selection"]["phase"] == "evaluating"
    assert _record_valid(pending.metadata["plan_selection"])
