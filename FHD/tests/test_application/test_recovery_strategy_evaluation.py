"""Independent SQL evidence qualifies recovery advice without granting execution authority."""

from __future__ import annotations

import copy
import json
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
    _method,
    bind_recovery_strategy,
    effective_recovery_strategy,
    observe_recovery_learning,
)
from app.application.agent_orchestrator.redecomposition import recovery_learning_candidate
from app.application.agent_orchestrator.result_verification import PROTOCOL, summarize_verification
from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, ToolValidationResult
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from app.db.models.agent import AgentRunRecord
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
    original_snapshots, databases, runtimes = {}, {}, {}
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
        name="A",
        original_node_id="original",
    ):
        nonlocal sequence
        sequence += 1
        directory = tmp_path / f"effect-{sequence}"
        directory.mkdir()
        memory, runner, run, original, context, readback, dispatches, _ = _runtime(
            directory, monkeypatch
        )
        database = directory / "actual-effect.sqlite3"
        databases[run.run_id] = database
        run.user_id = str(owner)
        assert name == "A" or outcome == "baseline"
        original.params["name"] = name
        run.message = f"Create {name}"
        context.update(
            user_id=str(owner),
            actor_id=str(owner),
            tenant_id=str(tenant),
            parent_run_id=parent or f"original-parent-{sequence}",
        )
        if mod_id:
            context["mod_id"] = mod_id
        run.metadata["runtime_context"] = copy.deepcopy(context)
        original.node_id = original_node_id
        initial = PlanGraph(
            plan_id=f"plan-{run.run_id}",
            intent="Create the requested business row",
            nodes=[
                WorkflowNode(
                    original.node_id,
                    original.tool_id,
                    original.action,
                    copy.deepcopy(original.params),
                )
            ],
        )
        run.plan_id = initial.plan_id
        run.metadata["plan"] = plan_to_dict(initial)
        write_spec = runner.dependencies.action_spec(original.tool_id, original.action)
        read_spec = ToolActionSpecV2(
            tool_id="custom_business",
            action="inspect",
            risk="low",
            idempotent=True,
            read_only=True,
        )
        dispatch_write = runner.executor.execute

        def independent_readback(**kwargs):
            if kwargs["step"].action != "inspect":
                return readback(**kwargs)
            with sqlite3.connect(database) as db:
                count = db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]
            matches = kwargs["output"].get("count") == count
            return {
                "status": "verified" if matches else "failed",
                "code": "inspection_readback_matches"
                if matches
                else "inspection_readback_mismatch",
                "checks": [
                    {
                        "check_id": "count",
                        "status": "passed" if matches else "failed",
                        "source": "separate_database_connection",
                        "evidence": {"count": count},
                    }
                ],
            }

        monkeypatch.setattr(
            "app.application.agent_orchestrator.verification_readback.verify_independent_result",
            independent_readback,
        )
        runtimes[run.run_id] = SimpleNamespace(
            runner=runner,
            context=context,
            dispatch_write=dispatch_write,
            readback=independent_readback,
            read_spec=read_spec,
            write_spec=write_spec,
        )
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

        inspect = AgentStep("inspect", "custom_business", "inspect", idempotent=True)
        write = AgentStep(
            "write",
            original.tool_id,
            original.action,
            params=copy.deepcopy(original.params),
            depends_on=["inspect"],
        )
        replacement = PlanGraph(
            plan_id=run.plan_id,
            intent=initial.intent,
            nodes=[
                WorkflowNode("inspect", "custom_business", "inspect", idempotent=True),
                WorkflowNode(
                    "write",
                    write.tool_id,
                    write.action,
                    copy.deepcopy(write.params),
                    depends_on=["inspect"],
                ),
            ],
        )
        proposal = {
            "base_version": 0,
            "reason": "Inspect current data before using the available write operation",
            "replacements": {original.node_id: ["inspect", "write"]},
            "output_sources": {original.node_id: "write"},
            "nodes": plan_to_dict(replacement)["nodes"],
        }
        failure_context = {
            "failures": [classify_local_failure(run, original).model_dump(mode="json")],
            "preserved_results": [],
        }
        run.metadata["plan_revision"] = {
            "version": 1,
            "superseded_step_ids": [original.step_id],
            "history": [
                {
                    "version": 1,
                    "base_version": 0,
                    "base_fingerprint": plan_fingerprint(initial),
                    "fingerprint": plan_fingerprint(replacement),
                    "proposal": proposal,
                    "local_failure": failure_context,
                }
            ],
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
                    "success": False,
                    "error_code": "tool_outcome_unknown",
                    "outcome": "unknown",
                    "reconciliation_required": True,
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
        make=make,
        repository=repository,
        reopen=reopen,
        factory=factory,
        original_snapshots=original_snapshots,
        databases=databases,
        runtimes=runtimes,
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
    return [event for event in repository.get(run_id).events if event.event_type == event_type]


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
        target="routing_policy",
        critique="model claims improvement",
        proposal=candidate,
        evidence={"score": 1.0, "approved": True, "holdout_passed": True},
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
    assert (
        len(_events(facts.repository, advice["source_run_id"], "recovery.strategy_promoted")) == 1
    )
    with sqlite3.connect(facts.databases[target.run_id]) as db:
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 0
    for owner, tenant in (("10", "7"), ("9", "8")):
        foreign = facts.make(owner=owner, tenant=tenant, outcome="baseline")
        assert effective_recovery_strategy(facts.reopen(), foreign) == {}


def test_late_original_outcome_withdraws_advice_once_and_survives_restart(recovery_facts):
    facts = recovery_facts
    _, target, advice = _qualify(facts)
    source_id = advice["source_run_id"]
    healthy_source = copy.deepcopy(facts.repository.get(source_id))
    original = copy.deepcopy(healthy_source.tool_calls[0].to_dict())
    late = copy.deepcopy(facts.original_snapshots[source_id])
    late.tool_calls[0].output = {
        "success": False,
        "outcome": "unknown",
        "error_code": "late_outcome_unknown",
        "execution": {"outcome": "unknown", "effect": "unknown"},
    }
    late.steps[0].output = copy.deepcopy(late.tool_calls[0].output)
    facts.repository.save(late)
    current = facts.repository.get(source_id)
    assert current.tool_calls[0].to_dict() == original
    assert current.metadata["recovery"]["state"] == "manual_reconciliation_required"
    assert len(_events(facts.repository, source_id, "plan.late_receipt_observed")) == 1
    # A lookup itself must audit the withdrawal before a later callback arrives.
    assert effective_recovery_strategy(facts.reopen(), target) == {}
    assert (
        facts.repository.get(source_id).metadata["recovery_learning"]["evaluation"]["status"]
        == "withdrawn"
    )
    assert len(_events(facts.repository, source_id, "recovery.strategy_withdrawn")) == 1
    for _ in range(2):
        observe_recovery_learning(facts.reopen(), facts.repository.get(source_id))
        assert effective_recovery_strategy(facts.reopen(), target) == {}
        evaluation = facts.repository.get(source_id).metadata["recovery_learning"]["evaluation"]
        assert evaluation["status"] == "withdrawn"
    assert len(_events(facts.repository, source_id, "recovery.strategy_withdrawn")) == 1
    withdrawn = facts.repository.get(source_id)
    # Fault-inject a later restoration of the genuinely verified source bytes.
    # Restoring business evidence must retain the original learning withdrawal.
    healthy_source.metadata["recovery_learning"] = copy.deepcopy(
        withdrawn.metadata["recovery_learning"]
    )
    healthy_source.events = copy.deepcopy(withdrawn.events)
    _inject_sql_snapshot(facts, healthy_source)
    assert effective_recovery_strategy(facts.reopen(), target) == {}
    observe_recovery_learning(facts.reopen(), facts.repository.get(source_id))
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


@pytest.mark.parametrize("replacement_failure_mode", ["no_effect", "unknown", "qc_rejected"])
def test_native_recovery_reads_independent_recommendation_and_withdraws_on_degradation(
    trusted_actor, monkeypatch, tmp_path, replacement_failure_mode
):
    outcomes, actor = [], None
    for index in range(4):
        if index == 3:
            # Inspect the original SQL before the fourth parent can ask for
            # recovery advice. No manual observer or lookup may activate it.
            published = [
                event
                for previous in outcomes
                for event in _events(
                    previous.repository, previous.completed.run_id, "recovery.strategy_promoted"
                )
            ]
            assert len(published) == 1
            source = outcomes[-1].repository.get(published[0].data["source_run_id"])
            evaluation = source.metadata["recovery_learning"]["evaluation"]
            assert evaluation["status"] == "active"
            assert evaluation["independent_sample_count"] >= 2
        outcome = _exercise_business_replacement(
            trusted_actor,
            monkeypatch,
            tmp_path / f"original-parent-{index}",
            inventory=False,
            use_strategy=True,
            actor=actor,
            customer_name=f"独立恢复验收客户-{index}",
            fail_replacement=index == 3,
            replacement_failure_mode=replacement_failure_mode,
        )
        actor = outcome.actor
        outcomes.append(outcome)

    assert len({outcome.parent.run_id for outcome in outcomes}) == 4
    latest = outcomes[-1]
    recovery = latest.recovery_context["recovery"]
    advice = recovery["learned_strategy"]
    assert advice["advisory_only"] is True
    assert recovery["decision_owner"] == "original_native_runtime"
    assert advice["source_run_id"] in {outcome.completed.run_id for outcome in outcomes[:3]}
    adopted = [
        event
        for event in latest.published.events
        if event.event_type == "recovery.strategy_adopted"
    ]
    assert len(adopted) == 1
    assert adopted[0].data["candidate_id"] == advice["candidate_id"]
    reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory, auto_create=False)
    # The original terminal hook must have withdrawn it before a lookup or
    # explicit replay can do maintenance and mask a missing automatic wire.
    evaluation = reopened.get(advice["source_run_id"]).metadata["recovery_learning"]["evaluation"]
    assert evaluation["status"] == "withdrawn"
    assert len(_events(reopened, advice["source_run_id"], "recovery.strategy_withdrawn")) == 1
    assert effective_recovery_strategy(reopened, latest.completed) == {}
    observe_recovery_learning(reopened, latest.completed)
    assert effective_recovery_strategy(reopened, latest.completed) == {}
    assert len(_events(reopened, advice["source_run_id"], "recovery.strategy_withdrawn")) == 1


def _pending_adoption(facts, source, previous, *, rename=False):
    """Run the real host binder against original SQL facts; execute no new effect."""
    candidate = copy.deepcopy(previous)
    original = candidate.steps[0]
    source_history = source.metadata["plan_revision"]["history"][-1]
    proposal = copy.deepcopy(source_history["proposal"])
    identities = {
        node["node_id"]: f"renamed-node-{index}" if rename else node["node_id"]
        for index, node in enumerate(proposal["nodes"])
    }
    source_slot = next(iter(proposal["replacements"]))
    old_group = proposal["replacements"][source_slot]
    old_output = proposal["output_sources"][source_slot]
    for node in proposal["nodes"]:
        node["node_id"] = identities[node["node_id"]]
        node["depends_on"] = [identities[value] for value in node.get("depends_on") or []]
        if node.get("next"):
            node["next"] = identities[node["next"]]
        if node["action"] == original.action:
            node["params"] = copy.deepcopy(original.params)
    proposal["replacements"] = {original.node_id: [identities[identity] for identity in old_group]}
    proposal["output_sources"] = {original.node_id: identities[old_output]}
    candidate.metadata["plan_revision"] = {
        "version": 1,
        "superseded_step_ids": [original.step_id],
        "history": [
            {
                "base_version": 0,
                "version": 1,
                "plan": copy.deepcopy(previous.metadata["plan"]),
                "proposal": proposal,
                "local_failure": {
                    "failures": [
                        classify_local_failure(previous, previous.steps[0]).model_dump(mode="json")
                    ],
                    "preserved_results": [],
                },
            }
        ],
    }
    candidate.metadata["plan"] = {
        **copy.deepcopy(previous.metadata["plan"]),
        "nodes": copy.deepcopy(proposal["nodes"]),
    }
    original.status = "skipped"
    candidate.steps.extend(
        AgentStep(
            node_id=node["node_id"],
            tool_id=node["tool_id"],
            action=node["action"],
            params=copy.deepcopy(node.get("params") or {}),
            depends_on=list(node.get("depends_on") or []),
        )
        for node in proposal["nodes"]
    )
    candidate.status = "queued"
    before = copy.deepcopy(facts.repository.get(previous.run_id).to_dict())
    bind_recovery_strategy(facts.repository, candidate, previous)
    assert facts.repository.get(previous.run_id).to_dict() == before
    return candidate


def _inject_sql_snapshot(facts, snapshot):
    """Simulate damaged durable evidence, not an authorized plan publication."""
    with facts.factory.begin() as db:
        record = db.get(AgentRunRecord, snapshot.run_id)
        assert record is not None
        assert record.user_id == snapshot.user_id
        record.status = snapshot.status
        record.payload_json = json.dumps(snapshot.to_dict(), ensure_ascii=False)


@pytest.mark.parametrize("damage", ["missing-history", "changed-method"])
def test_damaged_adoption_history_withdraws_original_sql_advice(recovery_facts, damage):
    facts = recovery_facts
    _, previous, advice = _qualify(facts)
    source = facts.repository.get(advice["source_run_id"])
    pending = _pending_adoption(facts, source, previous)
    adopted = [event for event in pending.events if event.event_type == "recovery.strategy_adopted"]
    assert len(adopted) == 1 and adopted[0].data["candidate_id"] == advice["candidate_id"]
    original_call = copy.deepcopy(previous.tool_calls[0].to_dict())
    # Storage fault injection is deliberate: ordinary commit_plan_revision
    # forbids publishing an adoption without its corresponding original graph.
    _inject_sql_snapshot(facts, pending)
    probe = facts.make(parent="later-recovery-context", outcome="baseline")
    assert (
        effective_recovery_strategy(facts.reopen(), probe)["candidate_id"] == advice["candidate_id"]
    )
    damaged = facts.repository.get(pending.run_id)
    if damage == "missing-history":
        damaged.metadata["plan_revision"]["history"] = []
    else:
        damaged.metadata["plan_revision"]["history"][-1]["proposal"]["nodes"][0]["action"] = (
            "different_inspection"
        )
    _inject_sql_snapshot(facts, damaged)
    for _ in range(2):
        assert effective_recovery_strategy(facts.reopen(), probe) == {}
        evaluation = facts.repository.get(source.run_id).metadata["recovery_learning"]["evaluation"]
        assert evaluation["status"] == "withdrawn"
        observe_recovery_learning(facts.reopen(), facts.repository.get(damaged.run_id))
    assert len(_events(facts.repository, source.run_id, "recovery.strategy_withdrawn")) == 1
    assert facts.repository.get(previous.run_id).tool_calls[0].to_dict() == original_call
    with sqlite3.connect(facts.databases[previous.run_id]) as db:
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 0


def test_host_adoption_generalizes_business_values_and_random_node_ids(recovery_facts):
    facts = recovery_facts
    _, _, advice = _qualify(facts)
    previous = facts.make(
        parent="different-business-request",
        name="A different customer",
        original_node_id="original-random-429",
        outcome="baseline",
    )
    source = facts.repository.get(advice["source_run_id"])
    candidate = _pending_adoption(facts, source, previous, rename=True)
    adopted = [
        event for event in candidate.events if event.event_type == "recovery.strategy_adopted"
    ]
    assert len(adopted) == 1 and adopted[0].data["candidate_id"] == advice["candidate_id"]
    assert len(candidate.tool_calls) == 1
    assert execution_result_proven_not_executed(candidate.tool_calls[0].output)
    with sqlite3.connect(facts.databases[previous.run_id]) as db:
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 0


def test_recovery_method_preserves_distinct_original_output_roles():
    original = [{"node_id": "old-left"}, {"node_id": "old-right"}]
    nodes = [
        {
            "node_id": "new-left",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "Customer A"},
        },
        {
            "node_id": "new-right",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "Customer B"},
        },
    ]
    proposal = {
        "nodes": nodes,
        "replacements": {
            "old-left": ["new-left", "new-right"],
            "old-right": ["new-left", "new-right"],
        },
        "output_sources": {"old-left": "new-left", "old-right": "new-right"},
    }
    expected = _method(proposal, original)
    assert expected is not None
    renamed = copy.deepcopy(proposal)
    aliases = {
        "old-left": "role-736",
        "old-right": "role-291",
        "new-left": "node-413",
        "new-right": "node-852",
    }
    for index, node in enumerate(renamed["nodes"]):
        node["node_id"] = aliases[node["node_id"]]
        node["params"]["unit_name"] = f"Another customer {index}"
    renamed["replacements"] = {
        aliases[slot]: [aliases[identity] for identity in group]
        for slot, group in proposal["replacements"].items()
    }
    renamed["output_sources"] = {
        aliases[slot]: aliases[identity] for slot, identity in proposal["output_sources"].items()
    }
    assert (
        _method(renamed, [{"node_id": aliases[node["node_id"]]} for node in original]) == expected
    )
    exchanged = copy.deepcopy(proposal)
    exchanged["output_sources"] = {"old-left": "new-right", "old-right": "new-left"}
    assert _method(exchanged, original) != expected


@pytest.mark.parametrize(
    "observation",
    ["active", "known_pending", "failed", "unknown", "terminal_unverified", "invalid_binding"],
)
def test_adopted_sql_receipt_waits_for_original_host_verification(
    recovery_facts, monkeypatch, isolated_circuit_state, observation
):
    from app.application.agent_orchestrator import step_execution as execution_module
    from app.infrastructure.xiaox.receipts import _pending_step

    facts = recovery_facts
    _, probe, advice = _qualify(facts)
    previous = facts.make(parent="adopted-qc-window", outcome="baseline")
    source = facts.repository.get(advice["source_run_id"])
    candidate = _pending_adoption(facts, source, previous)
    candidate.status = "running"
    # This evaluation fixture seeds the exact host-bound graph on original SQL.
    # Atomic revision admission is covered by the separate native chain.
    _inject_sql_snapshot(facts, candidate)
    runtime = facts.runtimes[candidate.run_id]
    runner = runtime.runner
    runner.repository = facts.repository
    specs = {"inspect": runtime.read_spec, "create": runtime.write_spec}
    runner.dependencies = SimpleNamespace(
        action_spec=lambda _tool, action: specs[action],
        validate=lambda tool, action, _params: ToolValidationResult(
            ok=True, tool_id=tool, action=action, spec=specs[action]
        ),
    )
    inspect, write = candidate.steps[-2:]
    initial_call = copy.deepcopy(candidate.tool_calls[0].to_dict())

    def execute(step, *, runtime_context):
        if step.action == "inspect":
            with sqlite3.connect(facts.databases[candidate.run_id]) as db:
                count = db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]
            return {"success": True, "count": count}
        if observation == "failed":
            return copy.deepcopy(previous.tool_calls[0].output)
        if observation == "known_pending":
            return {"success": True, "status": "accepted", "operation_id": "original-queued-write"}
        output = runtime.dispatch_write(step, runtime_context=runtime_context)
        if observation == "unknown":
            # The real row was committed; the original execution cannot confirm
            # its acknowledgment. Never substitute a no-effect receipt.
            return {
                "success": False,
                "outcome": "unknown",
                "error_code": "tool_outcome_unknown",
                "reconciliation_required": True,
                "execution": {"outcome": "unknown", "effect": "unknown"},
            }
        return output

    def readback(**kwargs):
        if observation != "known_pending" or kwargs["step"].action == "inspect":
            return runtime.readback(**kwargs)
        with sqlite3.connect(facts.databases[candidate.run_id]) as db:
            count = db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]
        assert count == 0
        return {
            "status": "inconclusive",
            "code": "operation_pending",
            "checks": [
                {
                    "check_id": "row",
                    "status": "unavailable",
                    "source": "separate_database_connection",
                    "evidence": {"count": count},
                }
            ],
        }

    runner.executor = SimpleNamespace(execute=execute)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        readback,
    )
    outputs = {}
    runner.execute_step(candidate, inspect, runtime_context=runtime.context, node_outputs=outputs)
    original_verify = execution_module.verify_step_result
    observed = []

    class ObservationOnly(Exception):
        pass

    def inspect_original_sql_before_qc(*, run, step, call, context):
        if step.step_id != write.step_id:
            return original_verify(run=run, step=step, call=call, context=context)
        current = facts.reopen().get(run.run_id)
        raw = next(item for item in current.tool_calls if item.call_id == call.call_id)
        assert raw.output == call.output
        assert raw.metadata["verification"] == {
            "protocol": PROTOCOL,
            "status": "pending",
            "accepted": False,
            "code": "awaiting_independent_readback",
            "call_id": raw.call_id,
            "checks": [],
        }
        if observation == "terminal_unverified":
            current.status = "completed"
            _inject_sql_snapshot(facts, current)
        elif observation == "invalid_binding":
            raw.metadata["verification_output_sha256"] = "damaged-durable-binding"
            _inject_sql_snapshot(facts, current)
        observe_recovery_learning(facts.reopen(), current)
        after = effective_recovery_strategy(facts.reopen(), probe)
        evaluation = facts.repository.get(source.run_id).metadata["recovery_learning"]["evaluation"]
        if observation in {"active", "known_pending"}:
            assert after["candidate_id"] == advice["candidate_id"]
            assert after["policy_version"] == advice["policy_version"]
            assert after["independent_sample_count"] == advice["independent_sample_count"]
            assert evaluation["status"] == "active"
            assert _events(facts.repository, source.run_id, "recovery.strategy_withdrawn") == []
        else:
            assert after == {}
            assert evaluation["status"] == "withdrawn"
            assert len(_events(facts.repository, source.run_id, "recovery.strategy_withdrawn")) == 1
        observed.append(raw.call_id)
        if observation in {"terminal_unverified", "invalid_binding"}:
            # The deliberately terminal or corrupted SQL snapshot must remain
            # unverified; do not repair it inside this negative control.
            raise ObservationOnly
        return original_verify(run=run, step=step, call=call, context=context)

    monkeypatch.setattr(execution_module, "verify_step_result", inspect_original_sql_before_qc)
    if observation in {"terminal_unverified", "invalid_binding"}:
        with pytest.raises(ObservationOnly):
            runner.execute_step(
                candidate, write, runtime_context=runtime.context, node_outputs=outputs
            )
    else:
        runner.execute_step(candidate, write, runtime_context=runtime.context, node_outputs=outputs)
    assert len(observed) == 1
    current = facts.reopen().get(candidate.run_id)
    assert current.tool_calls[0].to_dict() == initial_call
    with sqlite3.connect(facts.databases[candidate.run_id]) as db:
        expected = 0 if observation in {"failed", "known_pending"} else 1
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == expected
    if observation == "known_pending":
        current_write = next(item for item in current.steps if item.step_id == write.step_id)
        current_call = current.tool_calls[-1]
        assert current.status == "blocked"
        assert current.metadata["recovery"]["state"] == "result_pending"
        assert current_call.metadata["verification"]["accepted"] is False
        assert _pending_step(current, current_write, current_call)
    for _ in range(2):
        observe_recovery_learning(facts.reopen(), current)
        after = effective_recovery_strategy(facts.reopen(), probe)
        if observation in {"active", "known_pending"}:
            assert after["candidate_id"] == advice["candidate_id"]
            assert after["independent_sample_count"] == advice["independent_sample_count"]
            assert _events(facts.repository, source.run_id, "recovery.strategy_withdrawn") == []
        else:
            assert after == {}
            assert len(_events(facts.repository, source.run_id, "recovery.strategy_withdrawn")) == 1


@pytest.mark.parametrize("parameter", ["sql", "command", "method"])
def test_recovery_signature_keeps_full_method_around_normalized_references(parameter):
    first = "SELECT value FROM business WHERE id={{inspect.id}}"
    other = "DELETE FROM business WHERE id={{inspect.id}}"

    def proposal(reader, writer, method, business_name):
        return {
            "nodes": [
                {"node_id": reader, "tool_id": "business", "action": "inspect", "params": {}},
                {
                    "node_id": writer,
                    "tool_id": "business",
                    "action": "execute",
                    "params": {parameter: method, "name": business_name},
                    "depends_on": [reader],
                },
            ],
            "replacements": {"original": [reader, writer]},
            "output_sources": {"original": writer},
        }

    original = [{"node_id": "original"}]
    expected = _method(proposal("inspect", "execute", first, "Customer A"), original)
    renamed = proposal(
        "reader-random-8",
        "writer-random-9",
        first.replace("inspect.id", "reader-random-8.id"),
        "Different customer",
    )
    assert expected is not None and _method(renamed, original) == expected
    assert _method(proposal("inspect", "execute", other, "Customer A"), original) != expected
