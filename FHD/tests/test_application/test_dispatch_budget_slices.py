"""Original Run budgets reserve distinct child slices and settle real receipts once."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.infrastructure.xiaox.binding import (
    XiaoxBindingError,
    XiaoxBindingStore,
    dispatch_budget_units,
    reserve_dispatch_budget,
    settle_dispatch_budget,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_tools import _bind_goal, _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def batch(*amounts):
    parent = AgentRun(user_id="1", message="original dispatch", status="running")
    parent.metadata.update(runtime_context={"tenant_id": "7"}, ai_cost_budget_units=10)
    children = []
    for index, amount in enumerate(amounts):
        child = AgentRun(user_id="1", message=f"independent work {index}", status="queued")
        child.metadata.update(
            runtime_context={"parent_run_id": parent.run_id, "tenant_id": "7"},
            dispatch_contract={
                "requirements": {"task_id": str(index), "estimated_cost_units": amount}
            },
            task_context={"task_id": str(index)},
        )
        children.append(child)
    return parent, children


@pytest.mark.parametrize("amount", [None, True, -1, "3", float("inf"), float("nan")])
def test_missing_or_invalid_dispatch_estimates_cannot_reserve(amount):
    with pytest.raises(XiaoxBindingError):
        dispatch_budget_units({"requirements": {"estimated_cost_units": amount}})


def test_budget_units_are_integer_and_fractional_estimates_round_up():
    assert dispatch_budget_units({"requirements": {"estimated_cost_units": 2.01}}) == 3
    assert dispatch_budget_units({"requirements": {"budget_units": 0}}) == 0
    with pytest.raises(XiaoxBindingError):
        dispatch_budget_units({"requirements": {"budget_units": 2.0}})


def test_batch_reservation_has_no_partial_mutation_when_budget_is_insufficient():
    parent, children = batch(6, 5)
    before = [run.to_dict() for run in [parent, *children]]
    with pytest.raises(XiaoxBindingError) as error:
        reserve_dispatch_budget(parent, children)
    assert error.value.code == "budget_exceeded"
    assert [run.to_dict() for run in [parent, *children]] == before


def test_batch_slices_settle_once_and_unknown_effects_keep_unspent_budget():
    parent, children = batch(3.2, 5)
    first, second = children
    assert reserve_dispatch_budget(parent, children)
    assert parent.metadata["reserved_cost_units"] == 9
    assert first.metadata["ai_cost_budget_units"] == 4
    assert second.metadata["ai_cost_budget_units"] == 5
    assert not reserve_dispatch_budget(parent, children)

    first.status = "running"
    first.metadata["ai_cost_units_total"] = 1
    assert settle_dispatch_budget(parent, first)
    assert parent.metadata["reserved_cost_units"] == 8
    assert parent.metadata["ai_cost_units_total"] == 1
    assert not settle_dispatch_budget(parent, first)
    first.status = "completed"
    assert settle_dispatch_budget(parent, first)
    assert parent.metadata["reserved_cost_units"] == 5
    assert not settle_dispatch_budget(parent, first)

    second.status = "failed"
    second.metadata["ai_cost_units_total"] = 2
    second.final_output = {"reconciliation_required": True, "outcome": "unknown"}
    assert settle_dispatch_budget(parent, second)
    assert parent.metadata["reserved_cost_units"] == 3
    assert second.metadata["parent_budget_reservation"]["state"] == "held"
    assert parent.metadata["ai_cost_units_total"] == 3
    # The original persisted reservation survives reopening the same facts.
    parent, second = copy.deepcopy((parent, second))
    assert not settle_dispatch_budget(parent, second)
    second.final_output = {"outcome": "not_started"}
    assert settle_dispatch_budget(parent, second)
    assert parent.metadata["reserved_cost_units"] == 0
    assert parent.metadata["ai_cost_units_total"] == 3


@pytest.mark.parametrize("field", ["owner", "tenant", "parent"])
def test_foreign_child_cannot_reserve_or_release_budget(field):
    parent, children = batch(3)
    child = children[0]
    if field == "owner":
        child.user_id = "2"
    else:
        child.metadata["runtime_context"]["tenant_id" if field == "tenant" else "parent_run_id"] = (
            "other"
        )
    with pytest.raises(XiaoxBindingError) as error:
        reserve_dispatch_budget(parent, children)
    assert error.value.code == "owner_changed"
    assert "reserved_cost_units" not in parent.metadata


def test_existing_xiaox_call_remains_the_only_reservation_owner():
    parent, children = batch(3)
    child = children[0]
    parent.metadata["reserved_cost_units"] = 3
    parent.metadata["xiaox_runtime"] = {
        "calls": {
            "original": {
                "child_run_id": child.run_id,
                "child_task_id": "0",
                "reservation_units": 3,
            }
        }
    }
    assert not reserve_dispatch_budget(parent, children)
    assert not settle_dispatch_budget(parent, child)
    assert parent.metadata["reserved_cost_units"] == 3
    assert "parent_budget_reservation" not in child.metadata


def test_cancelled_employee_with_an_unsettled_nested_call_keeps_its_parent_slice():
    parent, children = batch(5)
    child = children[0]
    reserve_dispatch_budget(parent, children)
    child.status = "cancelled"
    child.metadata["reserved_cost_units"] = 2
    assert not settle_dispatch_budget(parent, child)
    assert parent.metadata["reserved_cost_units"] == 5
    child.metadata["reserved_cost_units"] = 0
    assert settle_dispatch_budget(parent, child)
    assert parent.metadata["reserved_cost_units"] == 0


def test_parallel_read_claims_atomically_compete_for_the_same_remaining_budget(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    store.update(run.run_id, lambda parent, _: parent.metadata.update(ai_cost_budget_units=10))
    generation = grant.binding.metadata["generation"]

    def claim(index):
        try:
            return store.claim_call(
                run.run_id,
                str(index),
                tool_id="customers",
                action="query",
                params={"keyword": str(index)},
                read_only=True,
                generation=generation,
                cost_units=1,
                budget_units=4,
            )
        except XiaoxBindingError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = list(pool.map(claim, range(3)))
    assert sum(isinstance(row, tuple) and row[1] for row in outcomes) == 2
    assert outcomes.count("budget_exceeded") == 1
    reopened = XiaoxBindingStore(store.repository)
    saved = reopened.get(run.run_id)
    assert saved.run.metadata["reserved_cost_units"] == 8
    assert len(saved.metadata["calls"]) == 2
    first_id, first = next(iter(saved.metadata["calls"].items()))
    call, created = store.claim_call(
        run.run_id,
        first_id,
        tool_id="customers",
        action="query",
        params=first["params"],
        read_only=True,
        generation=generation,
        cost_units=1,
        budget_units=4,
    )
    assert not created and call == first
    assert store.get(run.run_id).run.metadata["reserved_cost_units"] == 8
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(
            run.run_id,
            first_id,
            tool_id="customers",
            action="query",
            params=first["params"],
            read_only=True,
            generation=generation,
            cost_units=1,
            budget_units=5,
        )
    assert error.value.code == "call_conflict"


def test_budget_slice_does_not_license_parallel_side_effects(trusted_actor):
    store, run, grant = make_binding(trusted_actor())
    options = {
        "tool_id": "customers",
        "action": "create",
        "read_only": False,
        "generation": grant.binding.metadata["generation"],
        "cost_units": 1,
        "budget_units": 2,
    }
    store.claim_call(run.run_id, "first", params={"unit_name": "one"}, **options)
    with pytest.raises(XiaoxBindingError) as error:
        store.claim_call(run.run_id, "second", params={"unit_name": "two"}, **options)
    assert error.value.code == "call_in_progress"


def test_bridge_uses_frozen_dispatch_budget_for_the_registered_read_envelope(bridge_setup):
    setup = bridge_setup
    run = AgentRun(
        user_id=str(setup.actor.user_id), message="query original business data", status="running"
    )
    run.metadata.update(
        runtime_context=setup.actor.context,
        ai_cost_budget_units=10,
        dispatch_contract={"requirements": {"estimated_cost_units": 10}},
    )
    _bind_goal(run)
    setup.store.repository.save(run)
    grant = setup.store.create(run.run_id)
    result = _invoke(
        setup.bridge,
        grant.mcp_token,
        "execute_action",
        {
            "call_id": "read",
            "tool_id": "customers",
            "action": "query",
            "params": {},
        },
    )
    assert result["status"] == "completed", result
    call = setup.store.get(run.run_id).metadata["calls"]["read"]
    assert call["budget_units"] == call["budget_slice_units"] == 1
    assert setup.store.repository.get(call["child_run_id"]).metadata["ai_cost_budget_units"] == 1
