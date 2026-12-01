"""Original SQL revision evidence and in-flight policy retention, not live-model claims."""

from __future__ import annotations

import asyncio
import copy

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.replanning import (
    DECISIONS_KEY,
    POLICY_KEY,
    pin_planning_instructions,
    record_replanning_decision,
    replanning_summary,
)
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_runtime import Store, Transport
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_hierarchy_binding import (
    claim,
    node,
    revise,
    revision,
)
from tests.test_application.test_xiaox_hierarchy_binding import (
    hierarchy_actor as hierarchy_actor,
)


def test_revision_freezes_original_state_and_replay_does_not_duplicate_credit(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    first = revise(store, run, grant, revision(node())).run.metadata[DECISIONS_KEY][0]
    call, _ = claim(store, run, grant)
    proposal = revision(node(), node("remaining"), version=1, strategy="serial")
    second = revise(store, run, grant, proposal)
    rows = second.run.metadata[DECISIONS_KEY]
    assert rows[0] == first and len(rows) == 2
    assert rows[1]["before_state"]["calls"]["model-one"]["fingerprint"] == call["fingerprint"]
    assert rows[1]["before_state"]["calls"]["model-one"]["state"] == "claimed"
    assert rows[1]["before_plan_digest"] == first["after_plan_digest"]
    assert rows[1]["selected_strategy"] == "serial"
    assert all(row["behavior_probability"] is None for row in rows)
    assert all(len(row["features"]) == 16 for row in rows)
    assert [row["before_state"]["accounting_settled"] for row in rows] == [True, False]
    assert rows[1]["before_state"]["calls"]["model-one"]["reservation_state"] == "held"
    assert (
        rows[1]["reward_contract"]["assignment"] == "root_outcome_context_not_per_revision_credit"
    )
    assert rows[1]["before_state_sha256"] == canonical_digest(rows[1]["before_state"])
    event = next(event for event in second.run.events if event.event_id == rows[1]["event_id"])
    assert event.data["decision_sha256"] == rows[1]["decision_sha256"]
    assert event.sequence == rows[1]["event_sequence"]
    reopened = XiaoxBindingStore(
        SQLAlchemyAgentRunRepository(session_factory=hierarchy_actor.factory)
    )
    replay = revise(reopened, run, grant, proposal)
    assert replay.run.to_dict() == second.run.to_dict()


@pytest.mark.parametrize(
    "field", ["features", "behavior_probability", "before_state", "local_contract"]
)
def test_resigning_original_decision_cannot_change_its_sql_history(hierarchy_actor, field):
    store, run, grant = make_binding(hierarchy_actor)
    original = revise(store, run, grant, revision(node())).run.to_dict()

    def corrupt(parent, _metadata):
        row = parent.metadata[DECISIONS_KEY][0]
        row[field] = (
            {"forged": True}
            if field == "before_state"
            else [1.0] * 16
            if field == "features"
            else 1.0
        )
        row["decision_sha256"] = canonical_digest(
            {key: value for key, value in row.items() if key != "decision_sha256"}
        )
        next(event for event in parent.events if event.event_id == row["event_id"]).data[
            "decision_sha256"
        ] = row["decision_sha256"]

    with pytest.raises(ValueError, match="replanning decisions cannot change"):
        store.update(run.run_id, corrupt)
    assert store.get(run.run_id).run.to_dict() == original


def test_missing_decision_aborts_same_plan_transaction(hierarchy_actor, monkeypatch):
    store, run, grant = make_binding(hierarchy_actor)
    before = store.get(run.run_id).run.to_dict()
    monkeypatch.setattr(
        "app.domain.task_lifecycle.replanning.record_replanning_decision", lambda *_: None
    )
    with pytest.raises(ValueError, match="requires frozen replanning evidence"):
        revise(store, run, grant, revision(node()))
    assert store.get(run.run_id).run.to_dict() == before


def test_stale_save_and_policy_rollout_preserve_original_prompt_and_decisions(hierarchy_actor):
    store, run, grant = make_binding(hierarchy_actor)
    store.update(
        run.run_id,
        lambda parent, _: pin_planning_instructions(
            parent, "original instructions", source_sha="a" * 40, strategy_sha256="b" * 64
        ),
    )
    first = revise(store, run, grant, revision(node())).run
    stale = copy.deepcopy(first)
    second = revise(store, run, grant, revision(node("replacement"), version=1)).run
    stale.metadata.pop(POLICY_KEY)
    stale.metadata.pop(DECISIONS_KEY)
    store.repository.save(stale)
    reloaded = XiaoxBindingStore(
        SQLAlchemyAgentRunRepository(session_factory=hierarchy_actor.factory)
    )
    current = reloaded.get(run.run_id).run
    assert current.metadata[POLICY_KEY] == first.metadata[POLICY_KEY]
    assert current.metadata[DECISIONS_KEY] == second.metadata[DECISIONS_KEY]
    assert (
        pin_planning_instructions(
            current, "new release instructions", source_sha="c" * 40, strategy_sha256="d" * 64
        )
        == "original instructions"
    )
    with pytest.raises(ValueError, match="inflight planning policy cannot change"):
        reloaded.update(run.run_id, lambda parent, _: parent.metadata.pop(POLICY_KEY))


@pytest.mark.parametrize("has_admission_identity", [False, True])
def test_first_sdk_turn_retains_admission_source_after_rollout(
    setup_runtime, monkeypatch, has_admission_identity
):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    store.run.metadata["_xiaox_developer_instructions"] = "可信员工说明"
    if has_admission_identity:
        store.run.metadata.update(
            runtime_planning_source_sha="a" * 40,
            runtime_replanning_strategy_digest="b" * 64,
        )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_terminal_metrics.observed_source_sha",
        lambda: "c" * 40,
    )
    monkeypatch.setattr(
        "app.application.agent_runtime.instructions.REPLANNING_STRATEGY_PROMPT",
        "newly deployed guidance",
    )
    transport = Transport(store)
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))
    assert result["ok"] is True
    policy = store.run.metadata[POLICY_KEY]
    assert policy["instructions"] == transport.started[0] == "可信员工说明"
    assert policy["source_sha"] == ("a" * 40 if has_admission_identity else None)
    assert policy["strategy_sha256"] == ("b" * 64 if has_admission_identity else None)


@pytest.mark.parametrize("middle_state", ["completed", "reserved", "unknown"])
def test_late_model_settlement_does_not_assign_zero_or_shifted_revision_cost(middle_state):
    run = AgentRun("account", "original request", status="running")
    previous = None
    for index, (cost, state) in enumerate(
        [(4, "completed"), (4, middle_state), (14, "completed")], 1
    ):
        run.metadata.update(
            ai_cost_units_total=cost,
            xiaox_runtime={"model_requests": {"original-call": {"state": state}}},
        )
        plan = {
            "version": index,
            "root_run_id": run.run_id,
            "goal_contract_digest": "original-goal",
            "nodes": {},
        }
        event = run.add_event("runtime.hierarchy.revised")
        record_replanning_decision(
            run, previous, plan, {"parent_node_id": "root", "strategy": "serial"}, event
        )
        previous = plan
    frozen = copy.deepcopy(run.metadata[DECISIONS_KEY])
    run.metadata["ai_cost_units_total"] = 18
    run.status = "completed"
    run.add_event("run.completed")
    report = replanning_summary(run)
    intervals = list(report["decisions"].values())
    assert report["root_total_cost_units"] == 18
    assert report["before_first_revision_cost_units"] == 4
    assert intervals[2]["cost_units"] == 4
    if middle_state == "completed":
        assert [row["cost_units"] for row in intervals] == [0, 10, 4]
        assert sum(row["cost_units"] for row in intervals) + 4 == 18
    else:
        assert all(row["cost_units"] is None for row in intervals[:2])
        assert all(row["accounting_settled"] is False for row in intervals[:2])
    assert all(row["causal_effect"] is None for row in intervals)
    assert run.metadata[DECISIONS_KEY] == frozen


@pytest.mark.parametrize("terminal_cost", [float("nan"), float("inf"), -1, 3])
def test_invalid_or_decreasing_accounting_cannot_create_revision_cost(terminal_cost):
    run = AgentRun("account", "original request", status="completed")
    run.metadata.update(
        ai_cost_units_total=terminal_cost,
        replanning_decisions=[
            {
                "decision_id": "original",
                "event_id": "revision",
                "event_sequence": 1,
                "before_state": {"spent_units": 4, "accounting_settled": True},
            }
        ],
    )
    assert replanning_summary(run)["decisions"]["original"]["cost_units"] is None


@pytest.mark.parametrize("pending_state", ["claimed", "submitted", "unknown"])
def test_original_child_hold_blocks_cost_attribution_after_late_receipt(
    trusted_actor, pending_state
):
    store, run, grant = make_binding(trusted_actor())
    store.update(
        run.run_id,
        lambda parent, _: parent.metadata.update(
            ai_cost_units_total=4, ai_cost_budget_units=10, reserved_cost_units=0
        ),
    )
    call, created = store.claim_call(
        run.run_id,
        "metered-child",
        tool_id="sales",
        action="query",
        params={},
        read_only=True,
        cost_units=2,
        generation=grant.binding.metadata["generation"],
    )
    assert created and call["reservation_state"] == "held"
    receipt = {
        "task_id": call["child_task_id"],
        "run_id": "original-child",
        "status": "unknown",
        "ai_cost_units_total": 0,
    }
    if pending_state != "claimed":
        store.record_call(
            run.run_id,
            "metered-child",
            child_run_id="original-child",
            receipt=receipt if pending_state == "unknown" else None,
        )
    waiting = store.get(run.run_id).run
    event = waiting.add_event("runtime.hierarchy.revised")
    record_replanning_decision(
        waiting,
        None,
        {
            "version": 1,
            "root_run_id": run.run_id,
            "goal_contract_digest": waiting.metadata["runtime_goal_digest"],
            "nodes": {},
        },
        {"parent_node_id": "root", "strategy": "defer"},
        event,
    )
    frozen = copy.deepcopy(waiting.metadata[DECISIONS_KEY])
    assert frozen[0]["before_state"]["accounting_settled"] is False
    assert replanning_summary(waiting)["root_total_cost_units"] is None
    settled = store.record_call(
        run.run_id,
        "metered-child",
        child_run_id="original-child",
        receipt={**receipt, "status": "completed", "ai_cost_units_total": 6},
    ).run
    # Project the frozen observation alongside the later original ledger only.
    # This controlled accounting test does not publish a hierarchy or a success label.
    settled.metadata[DECISIONS_KEY] = frozen
    report = replanning_summary(settled)
    assert settled.metadata["reserved_cost_units"] == 0
    assert report["root_total_cost_units"] == 10
    assert report["before_first_revision_cost_units"] is None
    assert list(report["decisions"].values())[0]["cost_units"] is None
    assert report["reward"] is None
