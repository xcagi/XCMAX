"""Atomic task/run admission and stale execution receipt fences."""

from __future__ import annotations

import os
import threading
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import AgentRun, SQLAlchemyAgentRunRepository
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture(params=["sqlite", "postgres"])
def admission_sessions(request, tmp_path):
    from app.application.agent_orchestrator import task_execution_repository as task_queues

    with ExitStack() as resources, pytest.MonkeyPatch.context() as registry:
        # Retained failure tracebacks can keep queues alive after their schema is
        # dropped. Restore discovery before disposing this test's database.
        registry.setattr(task_queues, "_OPEN_REPOSITORIES", weakref.WeakSet(), raising=False)
        registry.setattr(task_queues, "_task_execution_repository", None)
        if request.param == "postgres":
            url = os.environ.get("XCAGI_TEST_AGENT_POSTGRES_URL")
            if not url:
                pytest.skip("requires CI PostgreSQL service")
            admin = create_engine(url)
            resources.callback(admin.dispose)
            schema = "task_admission_" + uuid.uuid4().hex
            with admin.begin() as db:
                db.exec_driver_sql(f'CREATE SCHEMA "{schema}"')

            def drop_schema():
                with admin.begin() as db:
                    db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')

            resources.callback(drop_schema)
            engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
        else:
            engine = create_engine(f"sqlite:///{tmp_path / 'admission.db'}")
        resources.callback(engine.dispose)
        yield sessionmaker(bind=engine)


def _scope_run(user_id: str, task_id: str, mod_id: str) -> AgentRun:
    run = AgentRun(user_id=user_id, message=task_id)
    run.metadata["task_context"] = {"task_id": task_id}
    run.metadata["runtime_context"] = {
        "tenant_id": "tenant-1",
        "_mod_authorization": {"mod_id": mod_id},
    }
    return run


@pytest.mark.parametrize("abort", [False, True])
def test_admission_uses_native_insert_results_atomically(admission_sessions, monkeypatch, abort):
    from sqlalchemy.dialects.postgresql import Insert
    from sqlalchemy.orm import Session

    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    original_execute = Session.execute

    def unknown_postgres_insert_count(db, statement, *args, **kwargs):
        result = original_execute(db, statement, *args, **kwargs)
        if isinstance(statement, Insert) and statement.table.name == "agent_tasks":
            # Preserve real PostgreSQL rows/transactions while ensuring no
            # caller depends on its optional INSERT rowcount. SQLite is unchanged.
            result.rowcount = -1
        return result

    monkeypatch.setattr(Session, "execute", unknown_postgres_insert_count)
    factory = admission_sessions
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    original = repo.save_in_session

    def fail_after_save(db, run):
        original(db, run)
        db.flush()
        raise RuntimeError("injected commit failure")

    run = _scope_run("owner", "unknown-rowcount-task", "mod")
    if abort:
        monkeypatch.setattr(repo, "save_in_session", fail_after_save)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            repo.create_task_run(run)
        with factory() as db:
            assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 0
        monkeypatch.setattr(repo, "save_in_session", original)
    saved, created = repo.create_task_run(run)
    assert created and saved.run_id == run.run_id
    duplicate = _scope_run("owner", "unknown-rowcount-task", "mod")
    recovered, created = repo.create_task_run(duplicate)
    assert not created and recovered.run_id == run.run_id
    with factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 1
        assert db.query(AgentTaskRecord).one().active_run_id == run.run_id
    assert repo.get(run.run_id).to_dict() == recovered.to_dict()
    assert repo.get(duplicate.run_id) is None


@pytest.mark.parametrize("durable", [False, True])
def test_task_projection_keeps_the_bound_run_until_a_new_attempt(tmp_path, durable):
    from app.application.agent_orchestrator import InMemoryAgentRunRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'task-generations.db'}")
    factory = sessionmaker(bind=engine)
    repo = (
        SQLAlchemyAgentRunRepository(session_factory=factory)
        if durable
        else InMemoryAgentRunRepository()
    )
    first = _scope_run("owner", "same-task", "mod")
    first.status = "running"
    repo.save(first)
    competing = _scope_run("owner", "same-task", "mod")
    competing.status = "completed"
    repo.save(competing)
    try:
        current = repo.get_task(user_id="owner", task_id="same-task", tenant_id="tenant-1")
        assert (current.active_run_id, current.status, current.run_count) == (
            first.run_id,
            "running",
            1,
        )
        competing.metadata["task_context"]["attempt"] = 2
        competing.status = "running"
        repo.save(competing)
        first.status = "completed"
        late_writer = (
            SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
            if durable
            else repo
        )
        late_writer.save(first)
        current = repo.get_task(user_id="owner", task_id="same-task", tenant_id="tenant-1")
        assert (current.active_run_id, current.attempt, current.run_count) == (
            competing.run_id,
            2,
            2,
        )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "conflict",
    [
        "",
        "params",
        "mod",
        "mod_id",
        "employee_id",
        "employee_tool_allowlist",
        "workspace_id",
        "mutation_policy",
    ],
)
def test_unified_task_concurrent_admission_uses_one_complete_sql_record(
    admission_sessions, monkeypatch, conflict
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
    from app.application.agent_orchestrator.unified_task import (
        UnifiedTaskConflictError,
        create_unified_task,
    )
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    factory = admission_sessions
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    repo._ensure_schema()
    barrier = threading.Barrier(2)
    original = AgentOrchestrator.start_task_from_plan

    def prepare(service, **kwargs):
        barrier.wait(timeout=10)
        return original(service, **kwargs)

    monkeypatch.setattr(AgentOrchestrator, "start_task_from_plan", prepare)

    def submit(index):
        context = {
            "tenant_id": "tenant-a",
            "_mod_authorization": {"mod_id": str(index if conflict == "mod" else 0)},
        }
        if conflict not in {"", "params", "mod"}:
            context[conflict] = (
                (["customers"] if index else ["customers.query"])
                if conflict == "employee_tool_allowlist"
                else str(index)
            )
        try:
            return create_unified_task(
                orchestrator=AgentOrchestrator(
                    repository=SQLAlchemyAgentRunRepository(
                        session_factory=factory, auto_create=False
                    )
                ),
                user_id="owner",
                task_id="shared-task",
                title="query",
                message="query",
                tool_id="customers",
                action="query",
                params={"keyword": str(index if conflict == "params" else 0)},
                runtime_context=context,
            )
        except UnifiedTaskConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, (0, 1)))
    successful = [result for result in results if not isinstance(result, Exception)]
    assert len(successful) == (1 if conflict else 2)
    assert len({result.run.run_id for result in successful}) == 1
    assert sum(not result.deduplicated for result in successful) == 1
    with factory() as db:
        assert db.query(AgentRunRecord).count() == 1
        task = db.query(AgentTaskRecord).one()
        assert task.active_run_id == successful[0].run.run_id
        assert task.status == "waiting_user"
    stored = repo.get(successful[0].run.run_id)
    assert stored.metadata["task_request_fingerprint"]
    assert stored.metadata["execution_authorization_scope"] == authorization_scope_hash(
        {**stored.metadata["runtime_context"], "user_id": "owner"}
    )
    assert len(stored.steps) == 1 and not stored.tool_calls


@pytest.mark.parametrize("initial_only", [True, False])
def test_task_admission_rolls_back_identity_if_run_persistence_fails(
    admission_sessions, monkeypatch, initial_only
):
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    factory = admission_sessions
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    original = repo.save_in_session

    def fail_after_save(db, run):
        original(db, run)
        db.flush()
        raise RuntimeError("injected commit failure")

    run = _scope_run("owner", "atomic-task", "mod")
    monkeypatch.setattr(repo, "save_in_session", fail_after_save)
    with pytest.raises(RuntimeError, match="injected"):
        repo.create_task_run(run, initial_only=initial_only)
    with factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 0


def test_admission_loser_rechecks_revoked_permission(
    admission_sessions, trusted_actor, monkeypatch
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.unified_task import (
        UnifiedTaskConflictError,
        create_unified_task,
    )
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord
    from app.db.models.permission import Role

    actor = trusted_actor(role="admission-reader", permissions=["customer.edit"])
    factory = admission_sessions
    winner = SQLAlchemyAgentRunRepository(session_factory=factory)
    winner._ensure_schema()
    loser = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    service = AgentOrchestrator(repository=loser)
    original = loser.create_task_run
    published = []

    def competing_publication(candidate, **kwargs):
        # A separate transaction wins after lookup, then the live role is revoked.
        saved, created = winner.create_task_run(candidate, **kwargs)
        assert created
        published.append(saved.run_id)
        with actor.factory.begin() as db:
            role = db.query(Role).filter_by(name="admission-reader").one()
            role.permissions.clear()
        return original(candidate, **kwargs)

    monkeypatch.setattr(loser, "create_task_run", competing_publication)
    with pytest.raises(UnifiedTaskConflictError):
        create_unified_task(
            orchestrator=service,
            user_id=str(actor.user_id),
            task_id="revoked-during-publication",
            title="query",
            message="query",
            tool_id="customers",
            action="batch_delete",
            params={"ids": [1]},
            runtime_context=actor.context,
        )
    with factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 1
    stored = winner.get(published[0])
    assert stored.status == "waiting_user" and not stored.tool_calls


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled", "rejected", "unknown"])
@pytest.mark.parametrize("durable", [False, True])
def test_late_run_saves_cannot_reopen_or_replace_a_protected_outcome(tmp_path, terminal, durable):
    import copy

    from app.application.agent_orchestrator import InMemoryAgentRunRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'terminal.db'}")
    repo = (
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        if durable
        else InMemoryAgentRunRepository()
    )
    run = _scope_run("owner", "finished-task", "mod")
    run.status = terminal
    if terminal == "unknown":
        run.metadata["non_retryable"] = True
    run.final_output = {"answer": "committed"}
    repo.save(run)
    try:
        for late_status in (
            "running",
            "waiting_user",
            "failed" if terminal == "completed" else "completed",
        ):
            stale = copy.deepcopy(run)
            stale.status, stale.final_output = late_status, {"answer": "stale"}
            returned = repo.save(stale)
            current = repo.get_task(user_id="owner", task_id="finished-task", tenant_id="tenant-1")
            assert current.status == returned.status == terminal
            assert returned.final_output["answer"] == "committed"
    finally:
        engine.dispose()


@pytest.mark.parametrize("durable", [False, True])
def test_planning_generation_requires_cas_and_rejects_late_saves(tmp_path, durable):
    import copy

    from app.application.agent_orchestrator import AgentStep, InMemoryAgentRunRepository
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict

    engine = create_engine(f"sqlite:///{tmp_path / 'planning-generation.db'}")
    factory = sessionmaker(bind=engine)
    repo = (
        SQLAlchemyAgentRunRepository(session_factory=factory)
        if durable
        else InMemoryAgentRunRepository()
    )
    waiting = _scope_run("owner", "planning-task", "mod")
    question = {"question": "Which scope?", "clarification": {"reason": "planning_scope"}}
    plan = PlanGraph(
        plan_id="planning-original",
        intent="query",
        metadata={"planning_clarification": True},
        nodes=[WorkflowNode("scope", "clarify", "ask", params=question)],
    )
    waiting.status, waiting.plan_id = "waiting_user", plan.plan_id
    waiting.steps = [AgentStep("scope", "clarify", "ask", params=question, status="waiting_user")]
    waiting.metadata["plan"] = plan_to_dict(plan)
    previous = repo.save(waiting)
    replacement = copy.deepcopy(previous)
    replacement.status = "queued"
    replacement.steps = [AgentStep("read", "print", "list", idempotent=True)]
    replacement.metadata["plan"] = plan_to_dict(
        PlanGraph(
            plan_id=plan.plan_id, intent="query", nodes=[WorkflowNode("read", "print", "list")]
        )
    )
    replacement.metadata["runtime_context"]["_planning_clarification_snapshot"] = canonical_hash(
        previous.to_dict()
    )
    replacement.add_event(
        "run.clarification_resumed",
        "scope answered",
        {
            "kind": "planning_scope",
            "step_id": previous.steps[0].step_id,
        },
    )
    try:
        with pytest.raises(ValueError, match="planning generation"):
            repo.save(copy.deepcopy(replacement))
        invalid = copy.deepcopy(replacement)
        invalid.metadata["runtime_context"]["_planning_clarification_snapshot"] = "wrong-snapshot"
        with pytest.raises(ValueError, match="planning generation"):
            repo.save_if_unchanged(invalid, previous)
        assert repo.get(previous.run_id) == previous
        assert repo.save_if_unchanged(replacement, previous)
        current = repo.get(previous.run_id)
        assert [step.tool_id for step in current.steps] == ["print"]
        current.status = "running"
        current = repo.save(current)
        current.status, current.steps[0].status = "completed", "completed"
        current.steps[0].output = {"success": True, "receipt": "committed"}
        completed = repo.save(current)
        writer = (
            SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
            if durable
            else repo
        )
        with pytest.raises(ValueError, match="planning generation"):
            writer.save(previous)
        assert repo.get(previous.run_id) == completed
        # Mutable context changes within the committed generation cannot bypass terminal receipts.
        late = copy.deepcopy(completed)
        late.metadata["runtime_context"]["turn_id"] = "late-observer"
        late.status, late.steps[0].status = "waiting_user", "waiting_user"
        late.steps[0].output = {}
        saved = writer.save(late)
        assert saved.status == "completed"
        assert saved.steps[0].output == completed.steps[0].output
    finally:
        engine.dispose()


@pytest.mark.parametrize("durable", [False, True])
def test_task_read_acknowledgement_cannot_replace_a_new_attempt(tmp_path, durable):
    from app.application.agent_orchestrator import InMemoryAgentRunRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'read-ack.db'}")
    factory = sessionmaker(bind=engine)
    repo = (
        SQLAlchemyAgentRunRepository(session_factory=factory)
        if durable
        else InMemoryAgentRunRepository()
    )
    original = _scope_run("owner", "read-task", "mod")
    original.status = "completed"
    repo.save(original)
    task = repo.get_task(user_id="owner", task_id="read-task", tenant_id="tenant-1")
    newer = _scope_run("owner", "read-task", "mod")
    newer.status = "waiting_user"
    newer.metadata["task_context"]["attempt"] = 2
    repo.save(newer)
    task.attention_state = ""
    task.metadata["read_at"] = "stale acknowledgement"
    writer = (
        SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        if durable
        else repo
    )
    try:
        returned = writer.save_task(task)
        assert (returned.active_run_id, returned.status, returned.attention_state) == (
            newer.run_id,
            "waiting_user",
            "",
        )
        assert returned.to_dict()["approval_status"] == "not_required"
        assert "read_at" not in returned.metadata
    finally:
        engine.dispose()


@pytest.mark.parametrize("in_session", [False, True])
def test_sql_snapshot_cas_cannot_publish_another_run(admission_sessions, in_session):
    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    original = repo.save(_scope_run("owner", "original-task", "mod"))
    unrelated = _scope_run("other-owner", "another-task", "mod")
    if in_session:
        with repo.transaction() as db:
            accepted = repo.save_if_unchanged_in_session(db, unrelated, original)
    else:
        accepted = repo.save_if_unchanged(unrelated, original)
    reopened = SQLAlchemyAgentRunRepository(session_factory=admission_sessions, auto_create=False)
    assert accepted is False
    assert reopened.get(original.run_id) == original
    assert reopened.get(unrelated.run_id) is None
    assert reopened.list_tasks(user_id="other-owner") == []


@pytest.mark.parametrize("status", ["running", "waiting_user", "completed"])
def test_sql_task_save_only_acknowledges_canonical_result(admission_sessions, status):
    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    run = _scope_run("owner", "read-task", "mod")
    run.status = status
    original = repo.save(run)
    if status == "completed":
        repo.archive_task(
            user_id="owner",
            task_id="read-task",
            tenant_id="tenant-1",
            archived_at="2026-11-30T00:00:00+00:00",
        )
    candidate = repo.get_task(user_id="owner", task_id="read-task", tenant_id="tenant-1")
    expected = candidate.to_dict()
    candidate.status, candidate.attention_state = "completed", ""
    candidate.title, candidate.root_run_id = "forged title", "another-root"
    candidate.workspace_id, candidate.archived_at = "another-workspace", ""
    candidate.metadata = {
        "read_at": "2026-11-30T00:01:00+00:00",
        "progress": {"percent": 100},
        "reconciliation_required": False,
        "task_request_fingerprint": "forged",
    }
    if status == "completed":
        expected["attention_state"], expected["unread_count"] = "", 0
        expected["metadata"] = {**expected["metadata"], "read_at": candidate.metadata["read_at"]}
    saved = repo.save_task(candidate)
    reopened = SQLAlchemyAgentRunRepository(session_factory=admission_sessions, auto_create=False)
    assert saved.to_dict() == expected
    assert (
        reopened.get_task(user_id="owner", task_id="read-task", tenant_id="tenant-1").to_dict()
        == expected
    )
    assert reopened.get(original.run_id) == original


def test_sql_task_backfill_uses_original_run_and_rejects_unbound_identity(admission_sessions):
    from app.application.agent_orchestrator.task_models import AgentTask, task_from_run
    from app.db.models.agent import AgentTaskRecord

    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    original = repo.save(_scope_run("owner", "original-task", "mod"))
    with admission_sessions.begin() as db:
        db.query(AgentTaskRecord).delete()
    candidate = task_from_run(original)
    candidate.status, candidate.title = "completed", "stale presentation"
    candidate.metadata["progress"] = {"percent": 100}
    saved = repo.save_task(candidate)
    assert saved.to_dict() == task_from_run(original).to_dict()
    for forged in (
        AgentTask(task_id="unbound", user_id="owner", title="no run"),
        AgentTask(
            task_id="another-task",
            user_id="owner",
            title="wrong task",
            tenant_id="tenant-1",
            active_run_id=original.run_id,
        ),
        AgentTask(
            task_id="original-task",
            user_id="other-owner",
            title="wrong owner",
            tenant_id="tenant-1",
            active_run_id=original.run_id,
        ),
    ):
        with pytest.raises(ValueError, match="任务"):
            repo.save_task(forged)
    with admission_sessions() as db:
        assert db.query(AgentTaskRecord).count() == 1


def test_sql_historical_task_ack_preserves_stored_facts(admission_sessions):
    from app.application.agent_orchestrator.task_models import AgentTask

    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    legacy = AgentTask(
        task_id="historical",
        user_id="owner",
        tenant_id="tenant-1",
        title="original title",
        status="completed",
        attention_state="result_unread",
        metadata={"retained": "legacy"},
    )
    with repo.transaction() as db:
        repo._save_task_record(db, legacy)
    candidate = repo.get_task(user_id="owner", task_id="historical", tenant_id="tenant-1")
    candidate.status, candidate.title, candidate.attention_state = "running", "changed", ""
    candidate.metadata = {"read_at": "2026-11-30T00:01:00+00:00", "retained": "overwritten"}
    saved = repo.save_task(candidate)
    assert saved.status == "completed" and saved.title == legacy.title
    assert saved.attention_state == ""
    assert saved.metadata == {"retained": "legacy", "read_at": candidate.metadata["read_at"]}
    assert repo.list_recent() == []


@pytest.mark.parametrize("planning_clarification", [False, True])
def test_prepared_task_is_not_persisted_or_executable(planning_clarification):
    from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    repo = InMemoryAgentRunRepository()
    service = AgentOrchestrator(repository=repo)
    kwargs = {
        "user_id": "owner",
        "message": "query",
        "plan": PlanGraph(
            plan_id="prepared",
            intent="query",
            metadata={"planning_clarification": True} if planning_clarification else {},
            nodes=[
                (
                    WorkflowNode(
                        node_id="scope",
                        tool_id="clarify",
                        action="ask",
                        params={
                            "question": "Which scope?",
                            "clarification": {"reason": "planning_scope"},
                        },
                    )
                    if planning_clarification
                    else WorkflowNode(
                        node_id="query",
                        tool_id="customers",
                        action="query",
                        params={"keyword": "x"},
                    )
                )
            ],
        ),
        "persist": False,
    }
    with pytest.raises(ValueError, match="未持久化"):
        service.start_run_from_plan(**kwargs)
    prepared = service.start_task_from_plan(**kwargs)
    assert prepared.status == "waiting_user"
    assert repo.get(prepared.run_id) is None
    assert repo.list_tasks(user_id="owner") == []


@pytest.mark.parametrize("durable", [False, True])
def test_exact_run_admission_does_not_create_a_second_task_or_save_a_losing_snapshot(
    tmp_path, durable
):
    import copy

    from app.application.agent_orchestrator import InMemoryAgentRunRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'exact-admission.sqlite'}")
    repository = (
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        if durable
        else InMemoryAgentRunRepository()
    )
    first, created = repository.create_task_run(
        _scope_run("owner", "first-task", "mod"), initial_only=False
    )
    assert created
    second = copy.deepcopy(first)
    second.message = "losing snapshot"
    second.metadata["task_context"]["task_id"] = "losing-task"
    try:
        returned, created = repository.create_task_run(second, initial_only=False)
        assert not created and returned.to_dict() == first.to_dict()
        assert repository.get(first.run_id).to_dict() == first.to_dict()
        assert (
            repository.get_task(user_id="owner", task_id="losing-task", tenant_id="tenant-1")
            is None
        )
    finally:
        engine.dispose()


@pytest.mark.parametrize("scope", ["standalone", "continuation", "child"])
def test_legacy_plan_admission_executes_once_across_sql_sessions(
    tmp_path, monkeypatch, trusted_actor, scope
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["customer.view", "business_db.read"])
    monkeypatch.setattr("app.application.customer_app_service.get_customers_session", actor.factory)
    engine = create_engine(f"sqlite:///{tmp_path / 'plan-race.sqlite'}")
    factory = sessionmaker(bind=engine)
    setup = SQLAlchemyAgentRunRepository(session_factory=factory)
    setup._ensure_schema()
    from app.infrastructure.workflow.checkpoint_bridge import open_run_checkpointer

    with open_run_checkpointer(setup):
        pass
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE observed_effects (run_id TEXT NOT NULL)")
    context = dict(actor.context)
    parent = None
    if scope != "standalone":
        context["task_id"] = "existing-task"
        parent = AgentRun(user_id=str(actor.user_id), message="parent", status="completed")
        parent.metadata["runtime_context"] = dict(context)
        apply_task_context(parent, context)
        setup.save(parent)
        context.update(parent_run_id=parent.run_id, root_run_id=parent.run_id)
        context["task_attempt"] = 2 if scope == "continuation" else 1
    plan = PlanGraph(
        plan_id="same-plan",
        intent="query",
        nodes=[
            WorkflowNode(
                node_id="query",
                tool_id="business_db",
                action="read",
                params={"entity": "customers"},
                risk="low",
                idempotent=True,
            )
        ],
    )
    barrier = threading.Barrier(2)
    second_effect = threading.Event()
    apply_plan = AgentOrchestrator._apply_plan

    def prepare(service, *args, **kwargs):
        result = apply_plan(service, *args, **kwargs)
        barrier.wait(timeout=10)  # Both independent repositories observed the run as absent.
        return result

    class ObservedTool:
        def execute(self, step, *, runtime_context):
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "INSERT INTO observed_effects (run_id) VALUES (?)", (runtime_context["run_id"],)
                )
                if connection.exec_driver_sql("SELECT count(*) FROM observed_effects").scalar() > 1:
                    second_effect.set()
            second_effect.wait(timeout=2)
            raw = {"success": True, "data": [], "total": 0, "page": 1, "per_page": 20}
            return {"success": True, "data": [], "total": 0, "raw": raw}

    monkeypatch.setattr(AgentOrchestrator, "_apply_plan", prepare)

    def submit(_):
        service = AgentOrchestrator(
            repository=SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False),
            tool_executor=ObservedTool(),
        )
        return service.start_run_from_plan(
            user_id=str(actor.user_id), message="query", plan=plan, runtime_context=context
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = list(pool.map(submit, (0, 1)))
        assert len({run.run_id for run in runs}) == 1
        with engine.connect() as connection:
            effects = connection.exec_driver_sql("SELECT run_id FROM observed_effects").all()
        assert [row[0] for row in effects] == [runs[0].run_id], [
            (run.status, run.error, [(step.status, step.error, step.output) for step in run.steps])
            for run in runs
        ]
        with factory() as db:
            assert db.query(AgentRunRecord).count() == (1 if parent is None else 2)
            tasks = db.query(AgentTaskRecord).all()
            assert len(tasks) == (2 if scope == "child" else 1)
            task = next(row for row in tasks if row.active_run_id == runs[0].run_id)
            assert task.attempt == (2 if scope == "continuation" else 1)
            if scope == "child":
                original = next(row for row in tasks if row.active_run_id == parent.run_id)
                assert original.task_id == "existing-task" and original.attempt == 1
                assert task.task_id != original.task_id
            elif scope == "continuation":
                assert task.task_id == "existing-task"
        if parent is not None:
            contract = setup.get(runs[0].run_id).metadata["subtask_contract"]
            assert contract["parent_run_id"] == parent.run_id
            assert contract["relation"] == (
                "continuation" if scope == "continuation" else "subtask"
            )
        assert setup.get(runs[0].run_id).status == "completed"
    finally:
        engine.dispose()


def test_unchanged_time_checks_preserve_the_complete_sql_snapshot(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    from tests.test_application.test_task_dispatcher import _assert_time_ledger_dialect
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions
    )
    _assert_time_ledger_dialect(setup, request)
    before = setup.store.repository.get(setup.run.run_id).to_dict()
    clock[0] += 5.0
    assert setup.store.reconcile_active_time(setup.run.run_id).run.to_dict() == before
    assert (
        setup.store.check_current(
            setup.run.run_id, generation=setup.grant.binding.metadata["generation"]
        ).run.to_dict()
        == before
    )
    assert setup.store.repository.get(setup.run.run_id).to_dict() == before


@pytest.mark.parametrize("changed_record", ["child", "parent"])
def test_unchanged_time_fold_rechecks_concurrent_child_and_parent_facts(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request, changed_record
):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository
    from app.application.agent_runtime.verification_budget import (
        finish_child_time,
        record_runtime_time,
        time_budget_write,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from tests.test_application.test_task_dispatcher import (
        _admit_deferred_timed_child,
        _assert_time_ledger_dialect,
        _start_original_timed_attempt,
    )
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    started = clock[0]
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions
    )
    _assert_time_ledger_dialect(setup, request)
    child = _admit_deferred_timed_child(setup, monkeypatch)
    repository = setup.store.repository
    before = repository.get(setup.run.run_id).to_dict()
    original_get = repository.get
    interleaved = []

    def get_then_publish_time(run_id):
        snapshot = original_get(run_id)
        if run_id == child.run_id and not interleaved:
            interleaved.append(True)
            fresh = SQLAlchemyAgentRunRepository(
                session_factory=admission_sessions, auto_create=False
            )
            if changed_record == "child":
                queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
                claim, _deadline = _start_original_timed_attempt(
                    fresh, queue, child, owner="new-time-worker", lease_seconds=60.0
                )
                clock[0] = started + 5.0
                finished = fresh.get(child.run_id)
                finished.metadata["execution"].update(state="idle", finished_at=utc_now_iso())
                with worker_claim_scope(fresh, claim, "new-time-worker"):
                    with time_budget_write(child.run_id):
                        finish_child_time(finished)
                        ClaimedRunRepository(fresh, claim, "new-time-worker").save(finished)
                assert fresh.get(setup.run.run_id).to_dict() == before
            else:
                clock[0] = started + 5.0
                XiaoxBindingStore(fresh).update(
                    setup.run.run_id,
                    lambda _run, metadata: record_runtime_time(metadata, started, clock[0]),
                )
            # The caller receives the genuinely earlier, unstarted child. Its
            # first fold is unchanged; only the SQL read set/CAS exposes the race.
        return snapshot

    monkeypatch.setattr(repository, "get", get_then_publish_time)
    settled = setup.store.reconcile_active_time(setup.run.run_id)
    assert interleaved == [True]
    assert settled.metadata["active_seconds"] == 5.0
    assert settled.metadata["active_reserved_seconds"] == 0.0
    assert settled.metadata["active_budget"]["measured"] == [[started, started + 5.0]]
    assert settled.metadata["active_budget"]["unconfirmed"] == {}
    persisted = original_get(setup.run.run_id)
    assert persisted.to_dict() == settled.run.to_dict()
    assert persisted.updated_at != before["updated_at"]
    assert original_get(child.run_id).tool_calls == []
