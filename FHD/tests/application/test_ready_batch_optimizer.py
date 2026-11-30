"""Actual HiGHS solves plus independent admission checks and failure fallbacks."""

import copy
import itertools
import random
from types import SimpleNamespace

import pytest

from app.application.workflow import ready_batch_optimizer as adapter
from app.application.workflow.resource_policy import ResourceDemand, select_ready_batch
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode


def problem(count=3):
    plan = PlanGraph(
        "optimization",
        "bounded ready selection",
        nodes=[WorkflowNode(str(index), "business_db", "read") for index in range(count)],
    )
    ids = [node.node_id for node in plan.nodes]
    demands = {
        identity: [ResourceDemand("tenant:1", "record", identity, "write")] for identity in ids
    }
    options = {
        "max_parallel": 2,
        "budget_units": 4,
        "costs": dict.fromkeys(ids, 2),
        "now": 1000.0,
        "time_limit_seconds": 0.2,
    }
    return plan, ids, demands, options


def baseline(plan, ids, demands, options):
    return select_ready_batch(
        plan,
        ids,
        demands,
        **{
            key: value
            for key, value in options.items()
            if key not in {"enabled", "time_limit_seconds"}
        },
    )


def fake_solver(monkeypatch, result=None, error=None):
    calls = []

    def solve(**kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(
        adapter,
        "_solver_api",
        lambda: (solve, lambda *args: args, lambda *args: args, "unit-test-double"),
    )
    return calls


def test_real_milp_improves_budget_limited_batch_without_changing_ready_set():
    pytest.importorskip("scipy.optimize")
    plan, ids, demands, options = problem()
    options.update(costs={"0": 3, "1": 2, "2": 2}, priorities={"0": 100, "1": 60, "2": 60})
    before = copy.deepcopy(plan)
    assert baseline(plan, ids, demands, options)["ready"] == ["0"]
    result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    assert set(result["ready"]) == {"1", "2"}
    assert result["reserved_cost_units"] == 4
    assert result["optimization"]["status"] == "optimal"
    assert result["optimization"]["scope"] == "ready_batch_only"
    assert result["optimization"]["version"]
    assert result["critical_path"]["uncertainty"] == "unknown"
    assert plan == before


def test_real_milp_respects_pairwise_and_active_resource_conflicts():
    pytest.importorskip("scipy.optimize")
    plan, ids, demands, options = problem()
    demands["0"] = [demands["1"][0], demands["2"][0]]
    options.update(budget_units=None, priorities={"0": 100, "1": 60, "2": 60})
    assert baseline(plan, ids, demands, options)["ready"] == ["0"]
    result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    assert set(result["ready"]) == {"1", "2"}
    options["active_demands"] = demands["1"]
    result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    assert result["ready"] == ["2"]
    assert result["blocked"] == {"0": "resource_conflict", "1": "resource_conflict"}


@pytest.mark.parametrize("hint", ["priority", "deadline", "age", "critical_path"])
def test_real_objective_accounts_for_each_host_scheduling_hint(hint):
    pytest.importorskip("scipy.optimize")
    plan, ids, demands, options = problem(4)
    if hint == "priority":
        options["priorities"] = {"3": 100}
    elif hint == "deadline":
        options["deadlines"] = {"3": 990.0}
    elif hint == "age":
        options["waiting_since"] = {"3": 0.0}
    else:
        options["estimates"] = {
            identity: {"seconds": 100 if identity == "3" else 1} for identity in ids
        }
    result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    assert result["optimization"]["optimal"] is True
    assert "3" in result["ready"] and len(result["ready"]) == 2


@pytest.mark.parametrize(
    "status,label",
    [
        (1, "limit_reached"),
        (2, "infeasible"),
        (3, "unbounded"),
        (4, "solver_error"),
        (99, "unknown"),
    ],
)
def test_nonoptimal_solver_status_never_promotes_a_feasible_incumbent(monkeypatch, status, label):
    plan, ids, demands, options = problem()
    fake_solver(monkeypatch, SimpleNamespace(status=status, success=False, x=[0, 1, 1]))
    result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    assert result["ready"] == baseline(plan, ids, demands, options)["ready"]
    assert result["optimization"]["status"] == label
    assert result["optimization"]["optimal"] is False
    assert result["optimization"]["used"] == "heuristic"


@pytest.mark.parametrize(
    "vector", [[1, 1, 1], [0.5, 0.5, 0], [1, 0], [float("nan"), 1, 0], [2, 0, 0]]
)
def test_original_policy_rejects_invalid_optimal_claim(monkeypatch, vector):
    plan, ids, demands, options = problem()
    fake_solver(monkeypatch, SimpleNamespace(status=0, success=True, x=vector))
    result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    assert result["optimization"]["status"] == "invalid_solution"
    assert result["ready"] == baseline(plan, ids, demands, options)["ready"]
    assert result["optimization"]["optimal"] is False


def test_recheck_rejects_solver_ignoring_live_resource_occupancy(monkeypatch):
    plan, ids, demands, options = problem()
    options["active_demands"] = demands["0"]
    fake_solver(monkeypatch, SimpleNamespace(status=0, success=True, x=[1, 1, 0]))
    result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    assert result["ready"] == ["1", "2"]
    assert result["optimization"]["status"] == "invalid_solution"


@pytest.mark.parametrize(
    "failure", ["unavailable", "solver_error", "busy", "disabled", "size_limit"]
)
def test_bounded_optional_backend_always_keeps_authorized_baseline(monkeypatch, failure):
    plan, ids, demands, options = problem(65 if failure == "size_limit" else 3)
    calls = fake_solver(monkeypatch, error=RuntimeError("solver failed"))
    if failure == "unavailable":

        def missing():
            raise ImportError("optional SciPy is not installed")

        monkeypatch.setattr(adapter, "_solver_api", missing)
    if failure == "disabled":
        options["enabled"] = False
    if failure == "busy":
        adapter._SOLVE_LOCK.acquire()
    try:
        result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    finally:
        if failure == "busy":
            adapter._SOLVE_LOCK.release()
    assert result["ready"] == baseline(plan, ids, demands, options)["ready"]
    assert result["optimization"]["status"] == failure
    assert not result["optimization"]["optimal"]
    assert bool(calls) is (failure == "solver_error")


def test_only_given_ready_nodes_enter_solver_and_host_limits_cannot_grow(monkeypatch):
    plan, ids, demands, options = problem(4)
    ids = ids[:3]
    plan.nodes[-1].condition = {"kind": "verification", "source": "0", "key": "result"}
    options.update(time_limit_seconds=1000, priorities={"3": 100})
    calls = fake_solver(monkeypatch, SimpleNamespace(status=0, success=True, x=[1, 1, 0]))
    result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
    assert "3" not in result["ready"] and len(calls[0]["c"]) == 3
    assert calls[0]["options"]["time_limit"] == 0.2
    assert calls[0]["options"]["node_limit"] == 256
    assert calls[0]["options"]["mip_rel_gap"] == 0.0


def test_actual_solver_matches_exhaustive_small_batch_objective(monkeypatch):
    pytest.importorskip("scipy.optimize")
    actual, Bounds, LinearConstraint, version = adapter._solver_api()
    captured = []

    def solve(**kwargs):
        captured.append(kwargs)
        return actual(**kwargs)

    monkeypatch.setattr(adapter, "_solver_api", lambda: (solve, Bounds, LinearConstraint, version))
    rng = random.Random(5105)
    for _ in range(10):
        plan, ids, demands, options = problem(6)
        options.update(
            budget_units=rng.randrange(3, 9),
            max_parallel=rng.randrange(2, 4),
            costs={identity: rng.randrange(1, 5) for identity in ids},
            priorities={identity: rng.randrange(-30, 60) for identity in ids},
        )
        for identity in ids:
            demands[identity] = [
                ResourceDemand("tenant:1", "record", str(rng.randrange(4)), "write")
            ]
        result = adapter.select_optimized_ready_batch(plan, ids, demands, **options)
        assert result["optimization"]["optimal"] is True, result
        objective = dict(zip(ids, captured[-1]["c"], strict=True))
        feasible = []
        for bits in itertools.product((0, 1), repeat=len(ids)):
            selection = [identity for identity, bit in zip(ids, bits, strict=True) if bit]
            if len(selection) > options["max_parallel"]:
                continue
            if sum(options["costs"][identity] for identity in selection) > options["budget_units"]:
                continue
            keys = [demands[identity][0].key for identity in selection]
            if len(keys) != len(set(keys)):
                continue
            feasible.append(sum(objective[identity] for identity in selection))
        assert sum(objective[identity] for identity in result["ready"]) == pytest.approx(
            min(feasible)
        )
