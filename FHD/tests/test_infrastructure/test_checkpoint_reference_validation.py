"""Checkpoint migration rejects incompatible references without rewriting history."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.infrastructure.workflow import checkpoint_bridge


def _source():
    run = SimpleNamespace(
        run_id="original-run", user_id="owner", metadata={"runtime_context": {"tenant_id": "one"}}
    )
    plan = PlanGraph(
        plan_id="accepted-plan", intent="read", nodes=[WorkflowNode("read", "business_db", "read")]
    )
    reference = {
        "backend": "langgraph",
        "schema_version": 1,
        "thread_id": checkpoint_bridge.run_checkpoint_thread(run, plan, parallel=False),
    }
    run.metadata["checkpoint"] = reference
    return run, plan, reference


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_run_checkpoint_rejects_noninteger_or_unknown_schema(version):
    run, plan, reference = _source()
    reference["schema_version"] = version
    before = copy.deepcopy(run.metadata)
    with pytest.raises(ValueError, match="检查点版本"):
        checkpoint_bridge.run_checkpoint_thread(run, plan, parallel=False)
    assert run.metadata == before


@pytest.mark.parametrize("thread", [None, "", "agent:old", 1])
def test_run_checkpoint_rejects_malformed_existing_pointer(thread):
    run, plan, reference = _source()
    reference["thread_id"] = thread
    before = copy.deepcopy(run.metadata)
    with pytest.raises(ValueError, match="检查点引用"):
        checkpoint_bridge.run_checkpoint_thread(run, plan, parallel=False)
    assert run.metadata == before


def test_existing_reference_does_not_prevent_accepted_new_plan_namespace():
    run, plan, reference = _source()
    source = checkpoint_bridge.run_checkpoint_thread(run, plan, parallel=False)
    assert source == reference["thread_id"]
    plan.nodes[0].params["query"] = "newly-accepted-input"
    assert checkpoint_bridge.run_checkpoint_thread(run, plan, parallel=False) != source
    assert run.metadata["checkpoint"]["thread_id"] == source


@pytest.mark.parametrize("fault", ["schema", "missing-state", "wrong-plan", "wrong-id"])
def test_bridge_rejects_incompatible_stored_state_without_repair(tmp_path, fault):
    with checkpoint_bridge.LanggraphCheckpointBridge.from_sqlite_path(
        tmp_path / "history.sqlite", tenant_id="tenant", run_namespace="run"
    ) as bridge:
        checkpoint_id = bridge.save("plan", 1, {"receipt": "original"}, ["done"])
        saver = bridge._saver
        config = bridge._config("plan", checkpoint_id)
        payload = copy.deepcopy(saver.get_tuple(config).checkpoint)
        if fault == "schema":
            payload["v"] = 999
        elif fault == "missing-state":
            payload["channel_values"].pop("__workflow__")
        elif fault == "wrong-plan":
            payload["channel_values"]["__workflow__"]["plan_id"] = "other-plan"
        else:
            payload["id"] = "other-checkpoint"
        kind, data = saver.serde.dumps_typed(payload)
        saver.conn.execute(
            "UPDATE checkpoints SET type=?, checkpoint=? WHERE checkpoint_id=?",
            (kind, data, checkpoint_id),
        )
        saver.conn.commit()
        before = saver.conn.execute("SELECT * FROM checkpoints").fetchall()
        for read in (
            lambda: bridge.get("plan", checkpoint_id),
            lambda: bridge.latest("plan"),
            lambda: bridge.list("plan"),
        ):
            with pytest.raises(ValueError, match="检查点"):
                read()
        assert saver.conn.execute("SELECT * FROM checkpoints").fetchall() == before
