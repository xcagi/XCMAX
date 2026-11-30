"""SQL waiting transitions must settle only the worker's verified original effects."""

from __future__ import annotations

import copy
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Query, sessionmaker

from app.application.agent_orchestrator.result_verification import verified_effect_receipt
from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_models import dispatched_run_state
from app.application.agent_orchestrator.task_execution_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.agent import AgentTaskExecutionRecord
from tests.fixtures.result_verification import _adapter, _runtime


@pytest.fixture
def waiting_effect(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'queue-receipts.sqlite'}")
    sessions = sessionmaker(bind=engine)
    runs = SQLAlchemyAgentRunRepository(session_factory=sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessions)

    def execute(
        *,
        target="waiting_approval",
        verified=True,
        commit=True,
        queue_owner=None,
        queue_tenant=None,
        extra_effect=False,
    ):
        memory, runner, run, step, context, _readback, dispatches, charges = _runtime(
            tmp_path, monkeypatch
        )
        runs.save(run)
        queued_run = copy.deepcopy(run)
        if queue_owner is not None:
            queued_run.user_id = queue_owner
        if queue_tenant is not None:
            queued_run.metadata["runtime_context"]["tenant_id"] = queue_tenant
        queue.enqueue(queued_run)
        claim = queue.claim("original-worker", lease_seconds=600)
        assert claim is not None
        assert queue.mark_open_effect(
            run.run_id,
            step.step_id,
            owner_id=claim.lease_owner,
            execution_count=claim.execution_count,
        )
        if extra_effect:
            assert queue.mark_open_effect(
                run.run_id,
                "unbound-effect",
                owner_id=claim.lease_owner,
                execution_count=claim.execution_count,
            )
        if not verified:
            _adapter(
                monkeypatch,
                lambda **_: {
                    "status": "inconclusive",
                    "code": "source_unavailable",
                    "checks": [],
                },
            )
        runner.repository = memory
        runner.execute_step(run, step, runtime_context=context, node_outputs={})
        assert len(dispatches) == len(charges) == 1
        assert verified_effect_receipt(run, step) is verified
        run.steps.append(
            AgentStep(
                node_id="next",
                tool_id="custom_business" if target == "waiting_approval" else "clarify",
                action="next",
                status="waiting_user",
            )
        )
        run.status = "waiting_user"
        run.final_output = {"execution_state": target}
        assert dispatched_run_state(run)[0] == (target if verified else "unknown")
        if commit:
            runs.save(run)
        return SimpleNamespace(
            run=run,
            step=step,
            queue=queue,
            runs=runs,
            claim=claim,
            business_database=tmp_path / "actual-effect.sqlite3",
        )

    yield execute
    engine.dispose()


def _finish(case, **kwargs):
    return case.queue.finish(
        case.run.run_id,
        kwargs.pop("owner_id", case.claim.lease_owner),
        kwargs.pop("target", "waiting_approval"),
        execution_count=kwargs.pop("execution_count", case.claim.execution_count),
        **kwargs,
    )


def _one_business_write(case):
    with sqlite3.connect(case.business_database) as db:
        assert db.execute("SELECT id,name FROM effects").fetchall() == [(1, "A")]


@pytest.mark.parametrize("target", ["waiting_approval", "waiting_input", "paused"])
def test_verified_sql_effect_can_yield_to_the_next_original_wait(waiting_effect, target):
    case = waiting_effect(target=target)
    original_call = case.runs.get(case.run.run_id).tool_calls[0].to_dict()
    assert case.queue.lifecycle(case.run.run_id)["effects"] == [case.step.step_id]
    settled = _finish(case, target=target)
    assert settled is not None and settled.state == target
    assert settled.last_error_code != "needs_verification"
    assert case.queue.lifecycle(case.run.run_id)["effects"] == []
    assert case.runs.get(case.run.run_id).tool_calls[0].to_dict() == original_call
    if target == "waiting_approval":
        assert case.queue.resolve_approval(case.run.run_id, "approve", case.run.user_id) is not None
        resumed = case.queue.claim("next-worker", lease_seconds=600)
        assert resumed is not None
        assert resumed.execution_count == case.claim.execution_count + 1
    _one_business_write(case)


@pytest.mark.parametrize(
    "variation",
    ["uncommitted", "wrong-owner", "wrong-tenant", "unverified", "extra-effect"],
)
def test_wait_does_not_settle_unproved_or_cross_scope_effects(waiting_effect, variation):
    case = waiting_effect(
        commit=variation != "uncommitted",
        verified=variation != "unverified",
        queue_owner="different-owner" if variation == "wrong-owner" else None,
        queue_tenant="different-tenant" if variation == "wrong-tenant" else None,
        extra_effect=variation == "extra-effect",
    )
    settled = _finish(case)
    assert settled is not None and settled.state == "unknown"
    assert settled.last_error_code == "needs_verification"
    effects = case.queue.lifecycle(case.run.run_id)["effects"]
    if variation == "extra-effect":
        assert effects == ["unbound-effect"]
    else:
        assert effects == [case.step.step_id]
    _one_business_write(case)


@pytest.mark.parametrize("stale", ["owner", "generation"])
def test_stale_worker_cannot_settle_even_verified_sql_receipts(waiting_effect, stale):
    case = waiting_effect()
    row = case.queue.get(case.run.run_id).to_dict()
    history = case.queue.lifecycle(case.run.run_id)
    assert (
        _finish(
            case,
            owner_id="stale-worker" if stale == "owner" else case.claim.lease_owner,
            execution_count=case.claim.execution_count + (stale == "generation"),
        )
        is None
    )
    assert case.queue.get(case.run.run_id).to_dict() == row
    assert case.queue.lifecycle(case.run.run_id) == history
    _one_business_write(case)


def test_lost_queue_cas_does_not_publish_receipt_settlement(waiting_effect, monkeypatch):
    case = waiting_effect()
    before = case.queue.lifecycle(case.run.run_id)
    row = case.queue.get(case.run.run_id).to_dict()
    update = Query.update

    def lose_transition(query, *args, **kwargs):
        if any(
            entry.get("entity") is AgentTaskExecutionRecord for entry in query.column_descriptions
        ):
            return 0
        return update(query, *args, **kwargs)

    monkeypatch.setattr(Query, "update", lose_transition)
    assert _finish(case) is None
    assert case.queue.get(case.run.run_id).to_dict() == row
    assert case.queue.lifecycle(case.run.run_id) == before
    _one_business_write(case)
