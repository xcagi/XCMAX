"""Independent SQL evidence qualifies recovery advice without granting execution authority."""

from __future__ import annotations

import copy
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.plan_revision import (
    classify_local_failure,
    plan_fingerprint,
    replacement_effects_safe,
)
from app.application.agent_orchestrator.recovery_learning import (
    effective_recovery_strategy,
    observe_recovery_learning,
)
from app.application.agent_orchestrator.redecomposition import recovery_learning_candidate
from app.application.agent_orchestrator.result_verification import summarize_verification
from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, ToolValidationResult
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from app.domain.task_lifecycle.results import execution_result_proven_not_executed
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.result_verification import _runtime
from tests.test_application.test_tool_execution_deadline import (
    isolated_circuit_state as isolated_circuit_state,
)
from tests.test_application.test_xiaox_plan_revision_customer import _exercise_business_replacement


@pytest.fixture
def recovery_facts(tmp_path, monkeypatch):
    """Collect actual failed calls and real independently read-back business effects."""
    engine = create_engine(f"sqlite:///{tmp_path / 'recovery-ledger.sqlite'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    original_snapshots, databases = {}, {}
    sequence = 0

    def make(
        *,
        parent=None,
        owner="9",
        tenant="7",
        mod_id="",
        outcome="completed",
        committed=True,
        tampered=False,
    ):
        nonlocal sequence
        sequence += 1
        directory = tmp_path / f"effect-{sequence}"
        directory.mkdir()
        memory, runner, run, original, context, _, dispatches, _ = _runtime(
            directory, monkeypatch
        )
        database = directory / "actual-effect.sqlite3"
        databases[run.run_id] = database
        run.user_id = str(owner)
        context.update(
            user_id=str(owner),
            actor_id=str(owner),
            tenant_id=str(tenant),
            parent_run_id=parent or f"original-parent-{sequence}",
        )
        if mod_id:
            context["mod_id"] = mod_id
        run.metadata["runtime_context"] = copy.deepcopy(context)
        original.node_id = "original"
        initial = PlanGraph(
            plan_id=f"plan-{run.run_id}",
            intent="Create the requested business row",
            nodes=[
                WorkflowNode(
                    "original", original.tool_id, original.action,
                    copy.deepcopy(original.params),
                )
            ],
        )
        run.plan_id = initial.plan_id
        run.metadata["plan"] = plan_to_dict(initial)
        write_spec = runner.dependencies.action_spec(original.tool_id, original.action)
        read_spec = ToolActionSpecV2(
            tool_id="custom_business", action="inspect", risk="low",
            idempotent=True, read_only=True,
        )
        dispatch_write = runner.executor.execute
        failure = {
            "success": False,
            "error_code": "capability_unavailable",
            "message": "controlled refusal before any business mutation",
            "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
        }
        runner.executor = SimpleNamespace(execute=lambda *_args, **_kwargs: copy.deepcopy(failure))
        runner.usage.record_tool_usage_refund = lambda *_args, **_kwargs: True
        runner.execute_step(run, original, runtime_context=context, node_outputs={})
        run.status = "failed"
        memory.save(run)
        assert original.status == "failed"
        assert execution_result_proven_not_executed(original.output)
        assert replacement_effects_safe(run, original)
        assert dispatches == []
        original_snapshots[run.run_id] = copy.deepcopy(run)
        original_call = copy.deepcopy(run.tool_calls[0].to_dict())
        if outcome == "baseline":
            return repository.save(run) if committed else run

        inspect = AgentStep(
            "inspect", "custom_business", "inspect", idempotent=True
        )
        write = AgentStep(
            "write", original.tool_id, original.action,
            params=copy.deepcopy(original.params), depends_on=["inspect"],
        )
        replacement = PlanGraph(
            plan_id=run.plan_id,
            intent=initial.intent,
            nodes=[
                WorkflowNode("inspect", "custom_business", "inspect", idempotent=True),
                WorkflowNode(
                    "write", write.tool_id, write.action, copy.deepcopy(write.params),
                    depends_on=["inspect"],
                ),
            ],
        )
        proposal = {
            "base_version": 0,
            "reason": "Inspect current data before using the available write operation",
            "replacements": {"original": ["inspect", "write"]},
            "output_sources": {"original": "write"},
            "nodes": plan_to_dict(replacement)["nodes"],
        }
        failure_context = {
            "failures": [classify_local_failure(run, original).model_dump(mode="json")],
            "preserved_results": [],
        }
        run.metadata["plan_revision"] = {
            "version": 1,
            "superseded_step_ids": [original.step_id],
            "history": [{
                "version": 1,
                "base_version": 0,
                "base_fingerprint": plan_fingerprint(initial),
                "fingerprint": plan_fingerprint(replacement),
                "proposal": proposal,
                "local_failure": failure_context,
            }],
        }
        run.metadata["plan"] = plan_to_dict(replacement)
        run.steps.extend([inspect, write])
        run.status = "running"
        # This fixture assembles the evaluation ledger around real frozen calls.
        # The native test below separately verifies the original SQL publication path.
        runner.repository = InMemoryAgentRunRepository()
        runner.repository.save(run)
        specs = {"inspect": read_spec, "create": write_spec}
        runner.dependencies = SimpleNamespace(
            action_spec=lambda _tool, action: specs[action],
            validate=lambda tool, action, _params: ToolValidationResult(
                ok=True, tool_id=tool, action=action, spec=specs[action]
            ),
        )

        def execute(step, *, runtime_context):
            if step.action == "inspect":
                with sqlite3.connect(database) as db:
                    count = db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]
                assert count == 0
                return {"success": True, "count": count}
            if outcome == "failed":
                return copy.deepcopy(failure)
            if outcome == "unknown":
                return {
                    "success": False, "error_code": "tool_outcome_unknown",
                    "outcome": "unknown", "reconciliation_required": True,
                    "execution": {"outcome": "unknown", "effect": "unknown"},
                }
            return dispatch_write(step, runtime_context=runtime_context)

        runner.executor = SimpleNamespace(execute=execute)
        outputs = {}
        runner.execute_step(run, inspect, runtime_context=context, node_outputs=outputs)
        runner.execute_step(run, write, runtime_context=context, node_outputs=outputs)
        run.status = "completed" if outcome == "completed" else "failed"
        with sqlite3.connect(database) as db:
            assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == (
                1 if outcome == "completed" else 0
            )
        assert run.tool_calls[0].to_dict() == original_call
        if outcome == "completed":
            assert summarize_verification(run)["accepted"] is True
            assert write.output["success"] is True
            assert run.tool_calls[-1].metadata["verification"]["accepted"] is True
        if tampered:
            run.tool_calls[-1].metadata["verification"]["checks"][0]["evidence"]["row_id"] = 999
        return repository.save(run) if committed else run

    def reopen():
        return SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)

    yield SimpleNamespace(
        make=make, repository=repository, reopen=reopen,
        original_snapshots=original_snapshots, databases=databases,
    )
    engine.dispose()


def _observe(facts, run):
    observe_recovery_learning(facts.repository, run)


def _qualify(facts, *, mod_id=""):
    sources = []
    for index in range(3):
        run = facts.make(parent=f"independent-{index}-{mod_id}", mod_id=mod_id)
        _observe(facts, run)
        sources.append(run)
    target = facts.make(parent=f"target-{mod_id}", outcome="baseline", mod_id=mod_id)
    advice = effective_recovery_strategy(facts.reopen(), target)
    assert advice, "Three real independent recovery families must qualify an advisory strategy"
    assert advice["source_run_id"] in {run.run_id for run in sources}
    return sources, target, advice


def _events(repository, run_id, event_type):
    return [
        event for event in repository.get(run_id).events if event.event_type == event_type
    ]


def test_generic_reflection_promotion_cannot_authorize_a_recovery_strategy(
    recovery_facts, monkeypatch, tmp_path
):
    from app.domain.neuro.evolution.self_reflection import SelfReflectionEngine

    facts = recovery_facts
    source = facts.make(parent="training-family")
    candidate = recovery_learning_candidate(source)
    monkeypatch.setenv("XCAGI_REFLECTION_LEDGER", str(tmp_path / "reflection.jsonl"))
    engine = SelfReflectionEngine()
    patch = engine.critique_and_propose(
        target="routing_policy", critique="model claims improvement",
        proposal=candidate, evidence={"score": 1.0, "approved": True, "holdout_passed": True},
    )
    for stage in ("shadow", "canary", "promoted"):
        patch = engine.advance(patch.patch_id, to_stage=stage)
        assert patch is not None
    assert patch.stage == "promoted"
    target = facts.make(outcome="baseline")
    before = copy.deepcopy(target.to_dict())
    assert effective_recovery_strategy(facts.reopen(), target) == {}
    assert facts.repository.get(target.run_id).to_dict() == before


def test_same_original_task_cannot_be_both_training_and_holdout_after_restart(recovery_facts):
    facts = recovery_facts
    for _ in range(3):
        _observe(facts, facts.make(parent="one-original-task"))
    _observe(facts, facts.make(parent="only-one-independent-task"))
    target = facts.make(outcome="baseline")
    assert effective_recovery_strategy(facts.reopen(), target) == {}


def test_real_failed_replacements_without_improvement_do_not_promote(recovery_facts):
    facts = recovery_facts
    source = facts.make(parent="training")
    _observe(facts, source)
    for index in range(2):
        failed = facts.make(parent=f"failed-holdout-{index}", outcome="failed")
        assert execution_result_proven_not_executed(failed.tool_calls[-1].output)
        _observe(facts, failed)
    target = facts.make(outcome="baseline")
    assert effective_recovery_strategy(facts.reopen(), target) == {}
    assert _events(facts.repository, source.run_id, "recovery.strategy_promoted") == []


@pytest.mark.parametrize("invalid", ["uncommitted", "tampered", "unknown"])
def test_only_original_committed_independent_business_facts_count_as_holdout(
    recovery_facts, invalid
):
    facts = recovery_facts
    _observe(facts, facts.make(parent="training"))
    _observe(facts, facts.make(parent="verified-holdout"))
    invalid_run = facts.make(
        parent="invalid-holdout",
        committed=invalid != "uncommitted",
        tampered=invalid == "tampered",
        outcome="unknown" if invalid == "unknown" else "completed",
    )
    _observe(facts, invalid_run)
    target = facts.make(outcome="baseline")
    assert effective_recovery_strategy(facts.reopen(), target) == {}


def test_independent_improvement_is_advisory_scoped_and_replay_safe(recovery_facts):
    facts = recovery_facts
    sources, target, advice = _qualify(facts)
    assert advice["advisory_only"] is True
    assert advice["independent_sample_count"] >= 2
    assert advice["recovery_success_rate"] >= 0.8
    assert advice["improvement"] >= 0.5
    original = copy.deepcopy(facts.repository.get(target.run_id).to_dict())
    for _ in range(2):
        for source in sources:
            observe_recovery_learning(facts.reopen(), source)
        repeated = effective_recovery_strategy(facts.reopen(), target)
        assert repeated["candidate_id"] == advice["candidate_id"]
    assert facts.repository.get(target.run_id).to_dict() == original
    assert len(_events(facts.repository, advice["source_run_id"], "recovery.strategy_promoted")) == 1
    with sqlite3.connect(facts.databases[target.run_id]) as db:
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 0
    for owner, tenant in (("10", "7"), ("9", "8")):
        foreign = facts.make(owner=owner, tenant=tenant, outcome="baseline")
        assert effective_recovery_strategy(facts.reopen(), foreign) == {}


def test_late_original_outcome_withdraws_advice_once_and_survives_restart(recovery_facts):
    facts = recovery_facts
    _, target, advice = _qualify(facts)
    source_id = advice["source_run_id"]
    original = copy.deepcopy(facts.repository.get(source_id).tool_calls[0].to_dict())
    late = copy.deepcopy(facts.original_snapshots[source_id])
    late.tool_calls[0].output = {
        "success": False, "outcome": "unknown", "error_code": "late_outcome_unknown",
        "execution": {"outcome": "unknown", "effect": "unknown"},
    }
    late.steps[0].output = copy.deepcopy(late.tool_calls[0].output)
    facts.repository.save(late)
    current = facts.repository.get(source_id)
    assert current.tool_calls[0].to_dict() == original
    assert current.metadata["recovery"]["state"] == "manual_reconciliation_required"
    assert len(_events(facts.repository, source_id, "plan.late_receipt_observed")) == 1
    for _ in range(2):
        observe_recovery_learning(facts.reopen(), facts.repository.get(source_id))
        assert effective_recovery_strategy(facts.reopen(), target) == {}
        evaluation = facts.repository.get(source_id).metadata["recovery_learning"]["evaluation"]
        assert evaluation["status"] == "withdrawn"
    assert len(_events(facts.repository, source_id, "recovery.strategy_withdrawn")) == 1


def test_legacy_raw_mod_scope_cannot_mix_holdouts_or_leak_recommendations(recovery_facts):
    facts = recovery_facts
    for index, mod_id in enumerate(("alpha", "beta", "beta")):
        run = facts.make(parent=f"initial-{index}", mod_id=mod_id)
        assert "_mod_authorization" not in run.metadata["runtime_context"]
        _observe(facts, run)
    alpha = facts.make(parent="alpha-target", mod_id="alpha", outcome="baseline")
    assert effective_recovery_strategy(facts.reopen(), alpha) == {}
    for index in range(2):
        _observe(facts, facts.make(parent=f"alpha-holdout-{index}", mod_id="alpha"))
    assert effective_recovery_strategy(facts.reopen(), alpha)["advisory_only"] is True
    foreign = facts.make(parent="foreign-target", mod_id="gamma", outcome="baseline")
    assert effective_recovery_strategy(facts.reopen(), foreign) == {}


def test_native_recovery_reads_independent_recommendation_and_withdraws_on_degradation(
    trusted_actor, monkeypatch, tmp_path
):
    outcomes, actor = [], None
    for index in range(4):
        outcome = _exercise_business_replacement(
            trusted_actor, monkeypatch, tmp_path / f"original-parent-{index}",
            inventory=False, use_strategy=True, actor=actor,
            customer_name=f"独立恢复验收客户-{index}", fail_replacement=index == 3,
        )
        actor = outcome.actor
        outcomes.append(outcome)
        observe_recovery_learning(outcome.repository, outcome.completed)

    assert len({outcome.parent.run_id for outcome in outcomes}) == 4
    latest = outcomes[-1]
    recovery = latest.recovery_context["recovery"]
    advice = recovery["learned_strategy"]
    assert advice["advisory_only"] is True
    assert recovery["decision_owner"] == "original_native_runtime"
    assert advice["source_run_id"] in {outcome.completed.run_id for outcome in outcomes[:3]}
    adopted = [
        event for event in latest.published.events
        if event.event_type == "recovery.strategy_adopted"
    ]
    assert len(adopted) == 1
    assert adopted[0].data["candidate_id"] == advice["candidate_id"]
    reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory, auto_create=False)
    assert effective_recovery_strategy(reopened, latest.completed) == {}
    evaluation = reopened.get(advice["source_run_id"]).metadata["recovery_learning"]["evaluation"]
    assert evaluation["status"] == "withdrawn"
    assert len(_events(reopened, advice["source_run_id"], "recovery.strategy_withdrawn")) == 1
    observe_recovery_learning(reopened, latest.completed)
    assert effective_recovery_strategy(reopened, latest.completed) == {}
    assert len(_events(reopened, advice["source_run_id"], "recovery.strategy_withdrawn")) == 1
