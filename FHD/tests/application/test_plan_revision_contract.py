"""Exact SQL revision CAS, immutable effects, and inherited admission boundaries."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.plan_revision import (
    MAX_PLAN_REVISIONS,
    PlanRevisionConflict,
    PlanRevisionError,
    commit_plan_revision,
    prepare_plan_revision,
    revise_plan,
    valid_plan_revision_update,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.workflow.workflow_types import (
    Branch,
    PlanGraph,
    WorkflowNode,
    plan_from_dict,
    plan_to_dict,
)


def node(name, depends=()):
    return WorkflowNode(
        node_id=name,
        tool_id="business_db",
        action="read",
        params={"entity": "products", "keyword": name},
        risk="low",
        idempotent=True,
        depends_on=list(depends),
    )


@pytest.fixture
def admitted(monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial", lambda *a, **k: None
    )
    spec = get_tool_action_spec("business_db", "read")
    assert spec is not None
    registry = {"business_db": {"actions": {"read": spec.to_dict()}}}
    plan = PlanGraph(
        plan_id="graph",
        intent="read original task",
        nodes=[node("done"), node("later", ["done"]), node("unused")],
    )
    first = AgentStep(
        "done",
        "business_db",
        "read",
        params=copy.deepcopy(plan.nodes[0].params),
        risk="low",
        idempotent=True,
        step_id="original-step",
        status="completed",
        attempt_count=1,
        started_at="2026-11-30T00:00:00+00:00",
        output={"success": True, "receipt_id": "original", "data": []},
    )
    call = ToolCall(
        step_id=first.step_id,
        node_id=first.node_id,
        tool_id=first.tool_id,
        action=first.action,
        params=copy.deepcopy(first.params),
        status="completed",
        output=copy.deepcopy(first.output),
        call_id="original-call",
    )
    run = AgentRun(
        user_id="owner",
        message="read original task",
        plan_id=plan.plan_id,
        intent=plan.intent,
        run_id="original-run",
        status="blocked",
        steps=[
            first,
            *[
                AgentStep(
                    n.node_id,
                    n.tool_id,
                    n.action,
                    params=copy.deepcopy(n.params),
                    risk=n.risk,
                    idempotent=n.idempotent,
                    depends_on=list(n.depends_on),
                    step_id="step-" + n.node_id,
                )
                for n in plan.nodes[1:]
            ],
        ],
        tool_calls=[call],
    )
    run.metadata.update(
        plan=plan_to_dict(plan),
        runtime_context={"tenant_id": "tenant-a", "user_id": "owner"},
        task_context={"task_id": "original-task"},
        ai_cost_budget_units=100,
        ai_cost_units_total=7,
        approval_receipt={"step_id": "step-later", "signature": "old-review"},
    )
    return run, registry


def prepare(run, plan, registry, **kwargs):
    return prepare_plan_revision(
        run,
        plan,
        expected_revision=kwargs.pop("expected_revision", 1),
        actor_id=kwargs.pop("actor_id", "owner"),
        reason=kwargs.pop("reason", "new evidence"),
        runtime_context=kwargs.pop(
            "runtime_context", {"tenant_id": "tenant-a", "user_id": "owner"}
        ),
        registry=registry,
        **kwargs,
    )


def changed_plan(run, name="added"):
    plan = plan_from_dict(run.metadata["plan"])
    assert plan is not None
    plan.nodes = [plan.nodes[0], plan.nodes[1], node(name, ["done"])]
    return plan


def test_sql_revision_preserves_effects_and_restarts_from_current_graph(tmp_path, admitted):
    run, registry = admitted
    engine = create_engine(f"sqlite:///{tmp_path / 'graph.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        repo.save(run)
        old = repo.get(run.run_id)
        assert old is not None
        proposal = changed_plan(old)
        revised = revise_plan(
            repo,
            run.run_id,
            proposal,
            expected_revision=1,
            actor_id="owner",
            reason="upstream supplied another required lookup",
            runtime_context=old.metadata["runtime_context"],
            registry=registry,
        )
        assert revised.status == "blocked"  # revision admission never dispatches
        fresh = SQLAlchemyAgentRunRepository(
            session_factory=sessionmaker(bind=engine), auto_create=False
        )
        stored = fresh.get(run.run_id)
        assert stored is not None
        assert stored.metadata["plan"]["revision"] == 2
        assert stored.metadata["plan"]["previous_revision"] == 1
        assert stored.tool_calls[0].to_dict() == old.tool_calls[0].to_dict()
        assert stored.steps[0].to_dict() == old.steps[0].to_dict()
        assert [step.node_id for step in stored.steps] == ["done", "later", "added"]
        assert stored.steps[1].step_id == "step-later"
        assert stored.metadata["ai_cost_units_total"] == 7
        assert stored.metadata["ai_cost_budget_units"] == 100
        history = stored.metadata["plan_revisions"][-1]
        assert history["previous_plan"] == old.metadata["plan"]
        assert history["removed_node_ids"] == ["unused"]
        assert history["previous_steps"][0]["step_id"] == "step-unused"
        assert history["previous_approval"]["approval_receipt"] == old.metadata["approval_receipt"]
        assert "approval_receipt" not in stored.metadata
        assert history["frozen_node_ids"] == ["done"]
        assert stored.events[-2].event_type == "workflow.graph_revised"
        projection = stored.events[-1]
        assert projection.event_type == "workflow.dependencies"
        assert projection.data["revision"] == 2
        assert {item["node_id"] for item in projection.data["nodes"]} == {"done", "later", "added"}
        assert "params" not in repr(projection.data)
    finally:
        engine.dispose()


def test_real_sql_two_writers_only_one_graph_cas_wins(tmp_path, admitted):
    run, registry = admitted
    path = tmp_path / "race.db"
    engines = [create_engine(f"sqlite:///{path}", connect_args={"timeout": 10}) for _ in range(2)]
    repos = [
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        for engine in engines
    ]
    try:
        repos[0].save(run)
        original = [repo.get(run.run_id) for repo in repos]
        candidates = [
            prepare(old, changed_plan(old, f"worker-{i}"), registry)
            for i, old in enumerate(original)
        ]
        barrier = Barrier(2)

        def update(i):
            barrier.wait(timeout=10)
            try:
                commit_plan_revision(repos[i], original[i], candidates[i])
                return True
            except PlanRevisionConflict:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(update, range(2)))
        assert sorted(results) == [False, True]
        latest = repos[0].get(run.run_id)
        winner = results.index(True)
        assert latest.metadata["plan"] == candidates[winner].metadata["plan"]
        assert len(latest.metadata["plan_revisions"]) == 1
        assert latest.tool_calls[0].call_id == "original-call"
    finally:
        for engine in engines:
            engine.dispose()


@pytest.mark.parametrize(
    "mutation", ["params", "condition", "depends_on", "parent", "routing", "delete"]
)
def test_already_dispatched_node_contract_is_frozen(admitted, mutation):
    run, registry = admitted
    plan = changed_plan(run)
    frozen = plan.nodes[0]
    if mutation == "params":
        frozen.params["keyword"] = "different"
    elif mutation == "condition":
        plan.nodes.append(node("independent"))
        frozen.condition = {"kind": "status", "source": "independent", "is": "completed"}
    elif mutation == "depends_on":
        frozen.depends_on = ["added"]
    elif mutation == "parent":
        frozen.parent_node_id = "later"
    elif mutation == "routing":
        frozen.next = "added"
    else:
        plan.nodes.remove(frozen)
    original = copy.deepcopy(run.to_dict())
    with pytest.raises(PlanRevisionError):
        prepare(run, plan, registry)
    assert run.to_dict() == original


@pytest.mark.parametrize(
    "scope", ["tenant_id", "user_id", "employee_id", "mod_id", "run_id", "task_id", "parent_run_id"]
)
def test_cross_scope_revision_rejected(admitted, scope):
    run, registry = admitted
    with pytest.raises(PlanRevisionError, match="作用域"):
        prepare(run, changed_plan(run), registry, runtime_context={scope: "other"})


def test_revoked_permission_blocks_new_graph_before_save(admitted, monkeypatch):
    run, registry = admitted
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial",
        lambda *a, **k: {"error_code": "revoked"},
    )
    with pytest.raises(PlanRevisionError, match="当前权限"):
        prepare(run, changed_plan(run), registry)


@pytest.mark.parametrize("fact", ["running", "active", "unknown", "non_retryable"])
def test_inflight_or_unknown_effect_requires_original_reconciliation(admitted, fact):
    run, registry = admitted
    if fact == "running":
        run.tool_calls[0].status = "running"
    elif fact == "active":
        run.metadata["execution"] = {"state": "active"}
    elif fact == "unknown":
        run.tool_calls[0].output.update(outcome="unknown", reconciliation_required=True)
    else:
        run.metadata["non_retryable"] = True
    with pytest.raises(PlanRevisionError):
        prepare(run, changed_plan(run), registry)


def test_revision_guard_rejects_ledger_or_budget_tampering(admitted):
    run, registry = admitted
    candidate = prepare(run, changed_plan(run), registry)
    assert valid_plan_revision_update(candidate, run)
    for mutate in (
        lambda c: c.tool_calls.clear(),
        lambda c: c.metadata.update(ai_cost_units_total=0),
        lambda c: c.metadata.update(ai_cost_budget_units=1000),
        lambda c: c.metadata["runtime_context"].update(tenant_id="other"),
        lambda c: c.steps[0].params.update(keyword="changed-effect"),
        lambda c: c.events.clear(),
    ):
        altered = copy.deepcopy(candidate)
        mutate(altered)
        assert not valid_plan_revision_update(altered, run)


def test_regular_save_cannot_retire_pending_steps_even_with_forged_revision(tmp_path, admitted):
    run, registry = admitted
    engine = create_engine(f"sqlite:///{tmp_path / 'regular.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        repo.save(run)
        original = repo.get(run.run_id)
        candidate = prepare(original, changed_plan(original), registry)
        with pytest.raises(ValueError, match="CAS"):
            repo.save(candidate)
        stored = repo.get(run.run_id)
        assert stored.to_dict() == original.to_dict()
    finally:
        engine.dispose()


def test_original_admitted_graph_survives_binding_revisions_and_stale_saves(tmp_path, admitted):
    run, registry = admitted
    raw = copy.deepcopy(run.metadata["plan"])
    run.metadata["dependency_original_plan"] = raw
    engine = create_engine(f"sqlite:///{tmp_path / 'raw-graph.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        repo.save(run)
        original = repo.get(run.run_id)
        candidate = prepare(original, changed_plan(original), registry)
        commit_plan_revision(repo, original, candidate)
        current = repo.get(run.run_id)
        assert current.metadata["dependency_original_plan"] == raw
        missing = copy.deepcopy(current)
        missing.metadata.pop("dependency_original_plan")
        missing.metadata.pop("plan_revisions")
        repo.save(missing)
        assert repo.get(run.run_id).metadata["dependency_original_plan"] == raw
        assert repo.get(run.run_id).metadata["plan_revisions"] == current.metadata["plan_revisions"]
        forged_history = repo.get(run.run_id)
        forged_history.metadata["plan_revisions"][0]["reason"] = "erased author intent"
        with pytest.raises(ValueError, match="图历史"):
            repo.save(forged_history)
        forged = repo.get(run.run_id)
        forged.metadata["dependency_original_plan"]["nodes"][0]["params"]["keyword"] = "forged"
        with pytest.raises(ValueError, match="原始任务图"):
            repo.save(forged)
        assert repo.get(run.run_id).metadata["dependency_original_plan"] == raw
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "change", ["add", "remove", "depends_on", "condition", "bindings", "join", "parent", "intent"]
)
def test_same_revision_cannot_silently_replace_structure(tmp_path, admitted, change):
    run, _ = admitted
    engine = create_engine(f"sqlite:///{tmp_path / 'unversioned.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        repo.save(run)
        previous = repo.get(run.run_id)
        candidate = copy.deepcopy(previous)
        plan = plan_from_dict(candidate.metadata["plan"])
        target = plan.nodes[1]
        if change == "add":
            plan.nodes.append(node("surprise"))
        elif change == "remove":
            plan.nodes.pop()
        elif change == "depends_on":
            target.depends_on = ["unused"]
        elif change == "condition":
            target.condition = {"kind": "status", "source": "unused", "is": "completed"}
        elif change == "bindings":
            target.input_bindings = {
                "keyword": {"source": "done", "path": "data.0", "schema": {"type": "string"}}
            }
        elif change == "join":
            target.join = "all_done"
        elif change == "parent":
            target.parent_node_id = "done"
        else:
            plan.intent = "another goal"
        candidate.metadata["plan"] = plan_to_dict(plan)
        with pytest.raises(PlanRevisionError, match="结构变更"):
            repo.save(candidate)
        assert repo.get(run.run_id).to_dict() == previous.to_dict()
        # Existing parameter binding still persists independently of topology.
        candidate = copy.deepcopy(previous)
        candidate.metadata["plan"]["nodes"][1]["params"]["keyword"] = "resolved"
        candidate.steps[1].params["keyword"] = "resolved"
        repo.save(candidate)
        assert repo.get(run.run_id).steps[1].params["keyword"] == "resolved"
    finally:
        engine.dispose()


@pytest.mark.parametrize("tamper", ["none", "candidates", "original_call", "unverified"])
def test_host_clarification_versions_only_original_verified_candidates(
    tmp_path, admitted, monkeypatch, tamper
):
    from app.application.agent_orchestrator.clarification import pause_for_ambiguous_target
    from app.application.agent_orchestrator.plan_revision import commit_host_clarification
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )

    run, _ = admitted
    rows = [{"id": 7, "name": "first"}, {"id": 8, "name": "second"}]
    source, call = run.steps[0], run.tool_calls[0]
    source.output = call.output = {"success": True, "data": copy.deepcopy(rows)}
    run.steps[1].params["keyword"] = "{{done.data.id}}"
    run.metadata["plan"]["nodes"][1]["params"] = copy.deepcopy(run.steps[1].params)
    run.status = "running"
    run.metadata["execution"] = {"state": "active"}
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **kwargs: {
            "status": "verified",
            "code": "source_read",
            "checks": [
                {
                    "check_id": "read",
                    "status": "passed",
                    "source": "original_read",
                    "evidence": {"rows": copy.deepcopy(rows)},
                }
            ],
        },
    )
    freeze_verification_contract(
        run,
        source,
        call,
        get_tool_action_spec(source.tool_id, source.action),
        run.metadata["runtime_context"],
    )
    bind_execution_receipt(call)
    assert verify_step_result(
        run=run, step=source, call=call, context=run.metadata["runtime_context"]
    )["accepted"]
    if tamper == "unverified":
        call.metadata["verification"]["accepted"] = False
    engine = create_engine(f"sqlite:///{tmp_path / 'question.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        repo.save(run)
        previous = repo.get(run.run_id)
        candidate = copy.deepcopy(previous)
        choices = copy.deepcopy(rows)
        if tamper == "candidates":
            choices[1]["id"] = 99
        assert pause_for_ambiguous_target(
            candidate,
            candidate.steps[1],
            choices,
            field="keyword",
            field_path=["keyword"],
            reference="done.data.id",
            projections=[choice["id"] for choice in choices],
        )
        if tamper == "original_call":
            candidate.tool_calls[0].output["data"][0]["id"] = 88
        if tamper != "none":
            with pytest.raises(PlanRevisionError, match="原始候选证据"):
                commit_host_clarification(repo, previous, candidate)
            assert repo.get(run.run_id).to_dict() == previous.to_dict()
            return
        with pytest.raises(ValueError, match="CAS"):
            repo.save(copy.deepcopy(candidate))
        commit_host_clarification(repo, previous, candidate)
        stored = repo.get(run.run_id)
        assert stored.status == "waiting_user"
        assert stored.metadata["plan"]["revision"] == 2
        assert stored.metadata["plan_revisions"][-1]["source"] == "host_ambiguous_reference"
        assert stored.tool_calls[0].to_dict() == previous.tool_calls[0].to_dict()
        assert stored.steps[1].tool_id == "clarify"
        assert (
            next(
                event
                for event in reversed(stored.events)
                if event.event_type == "workflow.dependencies"
            ).data["revision"]
            == 2
        )
    finally:
        engine.dispose()


def test_revision_count_and_budget_are_bounded(admitted):
    run, registry = admitted
    with pytest.raises(PlanRevisionConflict):
        prepare(run, changed_plan(run), registry, expected_revision=0)
    run.metadata["plan_revisions"] = [{}] * MAX_PLAN_REVISIONS
    with pytest.raises(PlanRevisionError, match="次数"):
        prepare(run, changed_plan(run), registry)
    run.metadata.pop("plan_revisions")
    run.metadata["ai_cost_budget_units"] = 6
    with pytest.raises(PlanRevisionError, match="预算"):
        prepare(run, changed_plan(run), registry)


def test_host_clarification_limit_leaves_original_graph_untouched(admitted):
    from app.application.agent_orchestrator.clarification import pause_for_ambiguous_target

    run, _ = admitted
    run.metadata["plan_revisions"] = [{}] * MAX_PLAN_REVISIONS
    original = copy.deepcopy(run.to_dict())
    assert not pause_for_ambiguous_target(
        run, run.steps[1], [{"id": 7}, {"id": 8}], field="keyword"
    )
    assert run.to_dict() == original


def test_legacy_plan_upgrades_without_rewriting_completed_receipt(admitted):
    run, registry = admitted
    legacy = plan_from_dict(run.metadata["plan"])
    legacy.protocol_version = 1
    run.metadata["plan"] = plan_to_dict(legacy)
    assert "revision" not in run.metadata["plan"]
    candidate = prepare(run, changed_plan(run), registry)
    assert candidate.metadata["plan"]["protocol_version"] == 2
    assert candidate.metadata["plan"]["revision"] == 2
    assert candidate.steps[0].to_dict() == run.steps[0].to_dict()
    assert valid_plan_revision_update(candidate, run)


def test_changed_prerequisite_cannot_rewrite_completed_descendant(admitted):
    run, registry = admitted
    plan = plan_from_dict(run.metadata["plan"])
    plan.nodes[0].depends_on = ["unused"]
    run.metadata["plan"] = plan_to_dict(plan)
    proposal = copy.deepcopy(plan)
    proposal.nodes[2].params["keyword"] = "another-input"
    with pytest.raises(PlanRevisionError, match="前置事实"):
        prepare(run, proposal, registry)


def test_revision_clears_current_grants_retains_history_and_execution_identity(admitted):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    run, registry = admitted
    run.metadata.update(
        plan_sha256=canonical_hash(run.metadata["plan"]),
        execution_idempotency_key="original-admission",
        dispatch={"approved_step_id": "step-later", "attempt": 2},
    )
    run.metadata["runtime_context"].update(
        _tool_approval_scope={"step_id": "step-later"}, _tool_approval_grants={"token": "old"}
    )
    candidate = prepare(run, changed_plan(run), registry)
    assert valid_plan_revision_update(candidate, run)
    assert candidate.metadata["plan_sha256"] == canonical_hash(candidate.metadata["plan"])
    assert candidate.metadata["execution_idempotency_key"] == "original-admission"
    assert candidate.metadata["dispatch"] == {"attempt": 2}
    assert "_tool_approval_grants" not in candidate.metadata["runtime_context"]
    history = candidate.metadata["plan_revisions"][-1]
    assert history["previous_runtime_approval"]["_tool_approval_grants"] == {"token": "old"}
    assert history["previous_dispatch_approval"] == "step-later"


@pytest.mark.parametrize("observed,expected_invalid", [(1, False), (2, True)])
def test_independent_sql_readback_controls_dependency_invalidation(
    tmp_path, admitted, monkeypatch, observed, expected_invalid
):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.dependency_recovery import (
        invalidate_dependencies,
        restore_dependency_evidence,
    )
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )

    run, _ = admitted
    engine = create_engine(f"sqlite:///{tmp_path / 'evidence.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE source_fact(version INTEGER)")
            connection.exec_driver_sql("INSERT INTO source_fact VALUES (1)")

        def readback(**kwargs):
            with engine.connect() as connection:
                actual = connection.exec_driver_sql("SELECT version FROM source_fact").scalar_one()
            expected = kwargs["call"].output["version"]
            matched = actual == expected
            return {
                "status": "verified" if matched else "failed",
                "code": "source_version_readback",
                "checks": [
                    {
                        "check_id": "source_version",
                        "status": "passed" if matched else "failed",
                        "source": "synthetic_sql_business_fact",
                        "evidence": {"expected": expected, "actual": actual},
                    }
                ],
            }

        monkeypatch.setattr(
            "app.application.agent_orchestrator.verification_readback.verify_independent_result",
            readback,
        )
        step, call = run.steps[0], run.tool_calls[0]
        step.output["version"] = call.output["version"] = 1
        freeze_verification_contract(
            run,
            step,
            call,
            get_tool_action_spec(step.tool_id, step.action),
            run.metadata["runtime_context"],
        )
        bind_execution_receipt(call)
        assert (
            verify_step_result(
                run=run, step=step, call=call, context=run.metadata["runtime_context"]
            )["accepted"]
            is True
        )
        repo.save(run)
        original = repo.get(run.run_id)
        with engine.begin() as connection:
            connection.exec_driver_sql("UPDATE source_fact SET version=?", (observed,))
        service = SimpleNamespace(_repo=repo)
        if not expected_invalid:
            with pytest.raises(PlanRevisionError, match="尚未证明"):
                invalidate_dependencies(
                    service,
                    run.run_id,
                    {"done"},
                    reason="verify source after notification",
                    receipt_id="original-call",
                    context=run.metadata["runtime_context"],
                )
            assert repo.get(run.run_id).to_dict() == original.to_dict()
        else:
            changed = invalidate_dependencies(
                service,
                run.run_id,
                {"done"},
                reason="source version changed",
                receipt_id="original-call",
                context=run.metadata["runtime_context"],
            )
            record = changed.metadata["dependency_invalidations"][-1]
            assert record["affected_node_ids"] == ["done", "later"]
            assert record["status"] == "invalid"
            assert record["receipt_ids"] == {"done": "original-call"}
            assert changed.tool_calls[0].output == original.tool_calls[0].output
            assert changed.steps[0].to_dict() == original.steps[0].to_dict()
            assert record["evidence"][0]["previous_verification"]["accepted"] is True
            assert record["evidence"][0]["verification"]["accepted"] is False
            assert not any(step.node_id.startswith("compensation_") for step in changed.steps)
            repeated = invalidate_dependencies(
                service,
                run.run_id,
                {"done"},
                reason="duplicate notification",
                receipt_id="original-call",
                context=run.metadata["runtime_context"],
            )
            assert len(repeated.metadata["dependency_invalidations"]) == 1
            assert len(repeated.tool_calls) == len(original.tool_calls)
            # A late worker that still sees v1 cannot erase the invalidation or
            # reinstall its former positive verification projection.
            repo.save(copy.deepcopy(original))
            held = repo.get(run.run_id)
            assert held.metadata["dependency_invalidations"][0]["status"] == "invalid"
            assert held.tool_calls[0].metadata["verification"]["accepted"] is False
            with pytest.raises(PlanRevisionError, match="尚未恢复"):
                restore_dependency_evidence(
                    service,
                    run.run_id,
                    record["invalidation_id"],
                    context=run.metadata["runtime_context"],
                )
            with engine.begin() as connection:
                connection.exec_driver_sql("UPDATE source_fact SET version=1")
            restored = restore_dependency_evidence(
                service,
                run.run_id,
                record["invalidation_id"],
                context=run.metadata["runtime_context"],
            )
            assert restored.metadata["dependency_invalidations"][0]["status"] == "restored"
            assert restored.tool_calls[0].output == original.tool_calls[0].output
            assert len(restored.tool_calls) == len(original.tool_calls)
            assert restored.tool_calls[0].metadata["verification"]["accepted"] is True
            repo.save(copy.deepcopy(held))
            assert (
                repo.get(run.run_id).metadata["dependency_invalidations"][0]["status"] == "restored"
            )
            assert repo.get(run.run_id).tool_calls[0].metadata["verification"]["accepted"] is True
    finally:
        engine.dispose()


def test_unbound_failure_cannot_invalidate_graph_or_start_compensation(tmp_path, admitted):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.dependency_recovery import invalidate_dependencies

    run, _ = admitted
    engine = create_engine(f"sqlite:///{tmp_path / 'unbound.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        repo.save(run)
        original = repo.get(run.run_id)
        with pytest.raises(PlanRevisionError, match="尚未证明"):
            invalidate_dependencies(
                SimpleNamespace(_repo=repo),
                run.run_id,
                {"done"},
                reason="producer claims invalid",
                receipt_id="original-call",
                context=run.metadata["runtime_context"],
            )
        assert repo.get(run.run_id).to_dict() == original.to_dict()
    finally:
        engine.dispose()


@pytest.mark.parametrize("success", [False, True])
def test_affected_compensation_attempts_are_distinct_from_success(admitted, monkeypatch, success):
    from app.application.agent_orchestrator.compensation import run_compensations

    run, _ = admitted
    run.steps[0].idempotent = False
    unrelated = copy.deepcopy(run.steps[0])
    unrelated.node_id, unrelated.step_id = "unrelated-effect", "unrelated-step"
    run.steps.append(unrelated)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.compensation._spec_for",
        lambda *a: {"tool_id": "business_db", "action": "undo"},
    )
    saved, effects = [], []

    def execute(*args):
        assert saved[-1]["compensation_results"][-1]["outcome"] == "unknown"
        effects.append(args)
        return {
            "success": success,
            "outcome": "completed" if success else "unknown",
            "reconciliation_required": not success,
        }

    for _ in range(2):
        run_compensations(
            run,
            plan=plan_from_dict(run.metadata["plan"]),
            node_ids={"done"},
            execute=execute,
            runtime_context=run.metadata["runtime_context"],
            persist=lambda current: saved.append(copy.deepcopy(current.metadata)),
        )
    assert len(effects) == 1
    assert run.metadata["compensated_node_ids"] == (["done"] if success else [])
    assert [record["node_id"] for record in run.metadata["compensation_results"]] == [
        "done",
        "done",
    ]
    assert all(
        record["node_id"] != "unrelated-effect" for record in run.metadata["compensation_results"]
    )


def test_success_flag_without_original_undo_receipt_cannot_settle_compensation(
    admitted, monkeypatch
):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.compensation import execute_authorized_compensation

    run, _ = admitted
    run.status = "failed"
    monkeypatch.setattr(
        "app.application.agent_orchestrator.result_verification.verified_effect_receipt",
        lambda current, step: step.node_id == "done",
    )
    effects = []

    def execute(current, step, **kwargs):
        effects.append(step.step_id)
        step.output, step.status = {"success": True}, "completed"

    service = SimpleNamespace(
        _repo=SimpleNamespace(save=lambda r: r),
        _can_auto_execute=lambda step: True,
        _step_cost_units=lambda step: 0,
        _execute_step=execute,
    )
    first = execute_authorized_compensation(
        service,
        run,
        "business_db",
        "read",
        {"entity": "products"},
        runtime_context=run.metadata["runtime_context"],
        source_step_id="original-step",
    )
    second = execute_authorized_compensation(
        service,
        run,
        "business_db",
        "read",
        {"entity": "products"},
        runtime_context=run.metadata["runtime_context"],
        source_step_id="original-step",
    )
    assert first["success"] is False and second["success"] is False
    assert first["error_code"] == "compensation_verification_required"
    assert len(effects) == 1
