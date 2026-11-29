from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import (
    AgentArtifact,
    AgentRun,
    AgentStep,
    LLMCall,
    MemoryReference,
    RetrievalCall,
    SQLAlchemyAgentRunRepository,
    ToolCall,
)


def test_retry_reuses_saved_chat_plan_without_another_model_request(monkeypatch):
    from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    service = AgentOrchestrator(repository=InMemoryAgentRunRepository())
    plan = PlanGraph(
        plan_id="saved-chat-plan",
        intent="query",
        nodes=[
            WorkflowNode(
                node_id="query",
                tool_id="customers",
                action="query",
                params={"keyword": "synthetic"},
                risk="low",
                idempotent=True,
            )
        ],
    )
    original = service.start_run_from_plan(
        user_id="7", message="query", plan=plan, auto_execute=False
    )
    original.status = "failed"
    service.save_run(original)
    assert not hasattr(service, "_plan")
    retried = service.retry_run(original.run_id, requested_by="7", auto_execute=False)
    assert retried.status == "queued"
    assert retried.run_id == original.run_id
    assert retried.steps[0].step_id == original.steps[0].step_id
    assert retried.steps[0].params == {"keyword": "synthetic"}
    assert retried.metadata["plan"]["nodes"][0]["tool_id"] == "customers"


@pytest.mark.parametrize("tenant", ["target", 7, True])
def test_sql_tenant_filter_precedes_limit_across_streaming_batches(tmp_path, tenant):
    engine = create_engine(f"sqlite:///{tmp_path / 'tenant-list.db'}")
    factory = sessionmaker(bind=engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    expected = []
    try:
        # Desired records are older than more than two streaming batches of
        # another tenant's records belonging to the same user.
        for index in range(2):
            run = AgentRun(user_id="owner", message=f"target-{index}")
            run.metadata["runtime_context"] = {"tenant_id": tenant}
            run.metadata["task_context"] = {"task_id": f"target-{index}"}
            repo.save(run)
            expected.insert(0, run.run_id)
        with factory.begin() as db:
            for index in range(205):
                run = AgentRun(user_id="owner", message=f"other-{index}")
                run.metadata["runtime_context"] = {"tenant_id": "other"}
                run.metadata["task_context"] = {"task_id": f"other-{index}"}
                repo.save_in_session(db, run)
        legacy = AgentRun(user_id="owner", message="no tenant")
        legacy.metadata["task_context"] = {"task_id": "legacy"}
        repo.save(legacy)
        outsider = AgentRun(user_id="different-user", message="same tenant other user")
        outsider.metadata["runtime_context"] = {"tenant_id": tenant}
        outsider.metadata["task_context"] = {"task_id": "outsider"}
        repo.save(outsider)
        fresh = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        assert [
            run.run_id for run in fresh.list_recent(user_id="owner", tenant_id=str(tenant), limit=2)
        ] == expected
        assert [
            run.run_id for run in fresh.list_recent(user_id="owner", tenant_id=str(tenant), limit=1)
        ] == expected[:1]
        assert fresh.list_recent(user_id="owner", tenant_id="missing", limit=2) == []
        assert fresh.list_recent(user_id="owner", tenant_id="target", limit=0) == []
        assert [
            run_id
            for run_id, _, _ in fresh.recent_task_refs(
                user_id="owner", tenant_id=str(tenant), limit=2
            )
        ] == expected
        assert fresh.recent_task_refs(user_id="owner", tenant_id="missing", limit=2) == []
        assert fresh.recent_task_refs(user_id="owner", tenant_id=str(tenant), limit=0) == []
        assert fresh.recent_task_refs(user_id="owner", tenant_id="", limit=2) == [
            (legacy.run_id, "legacy", "")
        ]
        assert [
            run.run_id for run in fresh.list_recent(user_id="owner", tenant_id="", limit=2)
        ] == [legacy.run_id]
    finally:
        engine.dispose()


def test_sql_mod_filter_precedes_limit_across_batches(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mod-list.db'}")
    factory = sessionmaker(bind=engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    try:
        visible = AgentRun(user_id="owner", message="visible")
        visible.metadata["runtime_context"] = {"_mod_authorization": {"mod_id": "a"}}
        repo.save(visible)
        with factory.begin() as db:
            for index in range(105):
                hidden = AgentRun(user_id="owner", message=f"hidden-{index}")
                hidden.metadata["runtime_context"] = {"_mod_authorization": {"mod_id": "b"}}
                repo.save_in_session(db, hidden)
        host = AgentRun(user_id="owner", message="host")
        repo.save(host)
        fresh = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        assert [
            run.run_id
            for run in fresh.list_recent(user_id="owner", tenant_id="", mod_id="a", limit=1)
        ] == [visible.run_id]
        assert [run.run_id for run in fresh.list_recent(user_id="owner", mod_id="", limit=1)] == [
            host.run_id
        ]
        assert fresh.list_recent(user_id="owner", mod_id="missing", limit=1) == []
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "tenant,mod,session,revision",
    [(1, "m", "s", 3.0), (True, True, 7, True), (1e20, "m", "s", 3), (10**25, "m", "s", 0)],
)
def test_runtime_scope_keeps_legacy_scalar_and_alias_semantics(
    tmp_path, tenant, mod, session, revision
):
    from app.application.agent_orchestrator import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.run_models import RunContextScope

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy-scope.db'}")
    try:
        scope = RunContextScope(str(tenant), str(mod), str(session), int(revision))
        for repository in (
            InMemoryAgentRunRepository(),
            SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine)),
        ):
            run = AgentRun("owner", "legacy identity")
            run.metadata["runtime_context"] = {
                "tenant_id": tenant,
                "mod_id": "",
                "active_mod_id": mod,
                "session_id": False,
                "conversation_id": session,
                "_conversation_revision": revision,
                "_mod_authorization": {"mod_id": "different authorization identity"},
            }
            repository.save(run)
            assert [
                item.run_id
                for item in repository.list_recent(user_id="owner", runtime_scope=scope, limit=1)
            ] == [run.run_id]
            assert repository.list_recent(user_id="other-owner", runtime_scope=scope, limit=1) == []
            assert repository.list_recent(user_id="owner", runtime_scope=scope, limit=0) == []
    finally:
        engine.dispose()


@pytest.mark.parametrize("backend", ["memory", "sql"])
def test_status_filter_precedes_matches_and_limit(tmp_path, backend):
    from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
    from app.application.agent_orchestrator.run_models import RunContextScope

    engine = create_engine(f"sqlite:///{tmp_path / 'status-list.db'}")
    try:
        repository = (
            InMemoryAgentRunRepository()
            if backend == "memory"
            else SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        )
        for index, status in enumerate(("waiting_user", "waiting_user", "completed")):
            run = AgentRun("owner", f"run-{index}")
            run.status = status
            run.plan_id = "wanted" if index != 1 else "different"
            run.metadata["runtime_context"] = {
                "tenant_id": "tenant",
                "mod_id": "mod",
                "session_id": "session",
                "_conversation_revision": 0,
            }
            repository.save(run)
            if index == 0:
                wanted = run.run_id
        service = AgentOrchestrator(repository=repository)
        scope = RunContextScope("tenant", "mod", "session", 0)
        assert [
            run.run_id
            for run in service.list_runs(
                user_id="owner",
                status="waiting_user",
                runtime_scope=scope,
                matches=lambda run: run.plan_id == "wanted",
                limit=1,
            )
        ] == [wanted]
        assert service.list_runs(status="waiting_user", runtime_scope=scope, limit=0) == []
        assert service.list_runs(status="failed", runtime_scope=scope) == []
    finally:
        engine.dispose()


def test_sql_waiting_query_does_not_deserialize_completed_history(tmp_path, monkeypatch):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_models import RunContextScope

    engine = create_engine(f"sqlite:///{tmp_path / 'waiting-list.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    runtime = {
        "tenant_id": "tenant",
        "mod_id": "mod",
        "session_id": "session",
        "_conversation_revision": 0,
    }
    try:
        waiting = AgentRun("owner", "original waiting run")
        waiting.status = "waiting_user"
        waiting.metadata["runtime_context"] = runtime
        repository.save(waiting)
        with factory.begin() as db:
            for index in range(105):
                completed = AgentRun("owner", f"completed-{index}")
                completed.status = "completed"
                completed.metadata["runtime_context"] = runtime
                repository.save_in_session(db, completed)
            for user, tenant in (("other-owner", "tenant"), ("owner", "other-tenant")):
                hidden = AgentRun(user, "waiting elsewhere")
                hidden.status = "waiting_user"
                hidden.metadata["runtime_context"] = {**runtime, "tenant_id": tenant}
                repository.save_in_session(db, hidden)

        decoded = []
        original_mapper = repository._record_to_run

        def record_to_run(record):
            decoded.append(record.run_id)
            return original_mapper(record)

        monkeypatch.setattr(repository, "_record_to_run", record_to_run)
        service = AgentOrchestrator(repository=repository)
        assert [
            run.run_id
            for run in service.list_runs(
                user_id="owner",
                status="waiting_user",
                runtime_scope=RunContextScope("tenant", "mod", "session", 0),
                limit=2,
            )
        ] == [waiting.run_id]
        assert decoded == [waiting.run_id]
        decoded.clear()
        assert (
            service.list_runs(
                user_id="owner",
                status="waiting_user",
                runtime_scope=RunContextScope("missing-tenant", "mod", "session", 0),
                limit=2,
            )
            == []
        )
        assert decoded == []
    finally:
        engine.dispose()


def test_sqlalchemy_agent_run_repository_persists_runs_across_instances(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'agent-runs.db'}")
    session_factory = sessionmaker(bind=engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=session_factory)

    run = AgentRun(user_id="u1", message="查数据库产品 XG-5003")
    run.intent = "business_db_read"
    run.steps.append(
        AgentStep(
            node_id="node_1",
            tool_id="business_db",
            action="read",
            params={"keyword": "XG-5003"},
            risk="low",
            idempotent=True,
            status="completed",
            output={"success": True},
        )
    )
    run.tool_calls.append(
        ToolCall(
            step_id=run.steps[0].step_id,
            node_id="node_1",
            tool_id="business_db",
            action="read",
            params={"keyword": "XG-5003"},
            status="completed",
            output={"success": True},
            cost_units=1,
            permission="business_db.read",
            duration_ms=12,
        )
    )
    run.llm_calls.append(
        LLMCall(
            provider_id="openai_compatible",
            provider="xcauto",
            model="xcauto-account",
            prompt_tokens=2,
            completion_tokens=3,
            total_tokens=5,
            latency_ms=12.5,
            cost_units=1,
            billing_status="metered",
            billing_source="estimated_token_units",
        )
    )
    run.retrieval_calls.append(
        RetrievalCall(
            query="合同条款",
            retriever="rag",
            source="contract-v1",
            top_k=1,
            chunks=[{"chunk_index": 0, "text": "付款条款", "score": 0.9}],
            citations=[{"index": 1, "source": "contract.pdf", "chunk_index": 0}],
        )
    )
    run.memory_references.append(
        MemoryReference(
            query="上次客户偏好",
            memory_type="user_memory",
            source="user_memory_rag",
            hits=[
                {
                    "chunk_id": "mem1",
                    "content": "客户偏好先看涂料类报价",
                    "score": 0.88,
                }
            ],
            summary="【UserMemoryRAG】客户偏好先看涂料类报价",
        )
    )
    run.artifacts.append(
        AgentArtifact(
            artifact_type="excel_records",
            name="报价.xlsx",
            source="excel_analysis",
            summary="Excel 入库记录",
            fields=[{"name": "产品名称"}],
            preview={"record_count": 1},
        )
    )
    run.metadata["cost_units_total"] = 1
    run.metadata["tool_call_count"] = 1
    run.metadata["llm_call_count"] = 1
    run.metadata["llm_token_total"] = 5
    run.metadata["llm_cost_units_total"] = 1
    run.metadata["ai_cost_units_total"] = 2
    run.metadata["retrieval_call_count"] = 1
    run.metadata["retrieval_chunk_count"] = 1
    run.metadata["citation_count"] = 1
    run.metadata["memory_reference_count"] = 1
    run.metadata["memory_hit_count"] = 1
    run.metadata["artifact_count"] = 1
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    run.metadata["task_context"] = {"task_id": "task-xg-5003"}
    first_event = run.add_event("run.created", "created")
    run.add_event("run.completed", "completed", {"ok": True})
    saved = repo.save(run)

    assert saved.run_id == run.run_id
    assert saved.steps[0].output["success"] is True

    restored_repo = SQLAlchemyAgentRunRepository(session_factory=session_factory)
    restored = restored_repo.get(run.run_id)

    assert restored is not None
    assert restored.run_id == run.run_id
    assert restored.intent == "business_db_read"
    assert restored.steps[0].params["keyword"] == "XG-5003"
    assert restored.tool_calls[0].tool_id == "business_db"
    assert restored.tool_calls[0].cost_units == 1
    assert restored.llm_calls[0].provider == "xcauto"
    assert restored.llm_calls[0].model == "xcauto-account"
    assert restored.llm_calls[0].total_tokens == 5
    assert restored.llm_calls[0].cost_units == 1
    assert restored.llm_calls[0].billing_status == "metered"
    assert restored.retrieval_calls[0].query == "合同条款"
    assert restored.retrieval_calls[0].source == "contract-v1"
    assert restored.retrieval_calls[0].citations[0]["source"] == "contract.pdf"
    assert restored.memory_references[0].query == "上次客户偏好"
    assert restored.memory_references[0].hits[0]["chunk_id"] == "mem1"
    assert restored.memory_references[0].summary.startswith("【UserMemoryRAG】")
    assert restored.artifacts[0].artifact_type == "excel_records"
    assert restored.artifacts[0].preview["record_count"] == 1
    assert restored.metadata["cost_units_total"] == 1
    assert restored.metadata["llm_token_total"] == 5
    assert restored.metadata["llm_cost_units_total"] == 1
    assert restored.metadata["ai_cost_units_total"] == 2
    assert restored.metadata["citation_count"] == 1
    assert restored.metadata["memory_hit_count"] == 1
    assert restored.metadata["artifact_count"] == 1
    assert [event.event_type for event in restored.events] == [
        "run.created",
        "run.completed",
        "run.state_changed",
    ]
    assert restored.events[-1].data["reason_event_id"] == restored.events[1].event_id

    recent = restored_repo.list_recent(user_id="u1", limit=10)
    assert [item.run_id for item in recent] == [run.run_id]

    task_runs = restored_repo.list_task_runs(user_id="u1", task_id="task-xg-5003")
    assert [item.run_id for item in task_runs] == [run.run_id]
    assert restored_repo.list_task_runs(user_id="u2", task_id="task-xg-5003") == []

    events_after_first = restored_repo.list_events(run.run_id, after_event_id=first_event.event_id)
    assert [event.event_type for event in events_after_first] == [
        "run.completed",
        "run.state_changed",
    ]

    task = restored_repo.get_task(
        user_id="u1",
        task_id="task-xg-5003",
        tenant_id="tenant-a",
    )
    assert task is not None
    assert task.active_run_id == run.run_id
    assert task.title == run.message
    assert task.to_dict()["progress"] == task.metadata["progress"]
    assert task.to_dict()["progress"]["percent"] == 99
    assert task.to_dict()["progress"]["total_units"] == 1
    assert (
        restored_repo.get_task(
            user_id="u1",
            task_id="task-xg-5003",
            tenant_id="tenant-b",
        )
        is None
    )
    assert [
        item.task_id
        for item in restored_repo.list_tasks(
            user_id="u1",
            tenant_id="tenant-a",
        )
    ] == ["task-xg-5003"]

    command = restored_repo.request_task_control(
        run.run_id,
        "pause",
        requested_by="u1",
    )
    process_two_repo = SQLAlchemyAgentRunRepository(session_factory=session_factory)
    durable_command = process_two_repo.latest_task_control(run.run_id)
    assert durable_command is not None
    assert durable_command.command_id == command.command_id
    assert durable_command.status == "requested"
    replacement = process_two_repo.request_task_control(
        run.run_id,
        "cancel",
        requested_by="u1",
    )
    latest = restored_repo.latest_task_control(run.run_id)
    assert latest is not None
    assert latest.command_id == replacement.command_id
    assert latest.action == "cancel"
    applied = process_two_repo.mark_task_control(
        replacement.command_id,
        "applied",
        applied_at="2026-08-12T12:00:00+00:00",
    )
    assert applied is not None
    assert applied.status == "applied"

    archived = process_two_repo.archive_task(
        user_id="u1",
        task_id="task-xg-5003",
        archived_at="2026-08-12T12:01:00+00:00",
    )
    assert archived is not None
    assert archived.archived_at == "2026-08-12T12:01:00+00:00"
    assert process_two_repo.list_tasks(user_id="u1", tenant_id="tenant-a") == []
    assert (
        len(
            process_two_repo.list_tasks(
                user_id="u1",
                tenant_id="tenant-a",
                include_archived=True,
            )
        )
        == 1
    )

    tenant_b_run = AgentRun(user_id="u1", message="同标识的另一租户任务")
    tenant_b_run.metadata["runtime_context"] = {"tenant_id": "tenant-b"}
    tenant_b_run.metadata["task_context"] = {"task_id": "task-xg-5003"}
    process_two_repo.save(tenant_b_run)
    assert (
        process_two_repo.get_task(
            user_id="u1",
            task_id="task-xg-5003",
            tenant_id="tenant-a",
        )
        is not None
    )
    assert (
        process_two_repo.get_task(
            user_id="u1",
            task_id="task-xg-5003",
            tenant_id="tenant-b",
        )
        is not None
    )
    assert process_two_repo.get_task(user_id="u1", task_id="task-xg-5003") is None


def test_desktop_repository_persists_four_tasks_concurrently(tmp_path, monkeypatch) -> None:
    from app.db import _create_engine_for_url

    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    engine = _create_engine_for_url(f"sqlite:///{tmp_path / 'agent-runs-concurrent.db'}")
    session_factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=session_factory)

    try:
        repository._ensure_schema()
        barrier = threading.Barrier(4)

        def persist_task(index: int) -> str:
            run = AgentRun(user_id="desktop-user", message=f"并发任务 {index}")
            run.metadata["runtime_context"] = {"tenant_id": "tenant-1"}
            run.metadata["task_context"] = {
                "task_id": f"desktop-task-{index}",
                "title": f"并发任务 {index}",
            }
            barrier.wait(timeout=5)
            return repository.save(run).run_id

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(persist_task, index) for index in range(4)]
            saved_run_ids = [future.result(timeout=10) for future in futures]

        assert len(set(saved_run_ids)) == 4
        tasks = repository.list_tasks(user_id="desktop-user", tenant_id="tenant-1")
        assert {task.task_id for task in tasks} == {
            "desktop-task-0",
            "desktop-task-1",
            "desktop-task-2",
            "desktop-task-3",
        }
    finally:
        engine.dispose()


def test_sql_plain_save_locks_before_reading_concurrently_returned_evidence(tmp_path, monkeypatch):
    from sqlalchemy import event

    from app.application.agent_orchestrator import chat_trace

    url = f"sqlite:///{tmp_path / 'save-receipt-race.sqlite'}"
    engines = [create_engine(url) for _ in range(2)]
    repo, writer = [
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=e)) for e in engines
    ]
    original = repo.save(AgentRun(user_id="owner", message="write", status="running"))
    writer._ensure_schema()
    stale = repo.get(original.run_id)
    monkeypatch.setattr(chat_trace, "get_agent_run_repository", lambda: writer)
    injected = []

    def returned_before_write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE agent_runs") and not injected:
            injected.append(True)
            chat_trace.mark_chat_stream_interrupted(
                original, pending=True, reason="consumer_closed"
            )
            chat_trace.record_legacy_stream_tool_receipt(
                original, sequence=1, record={"receipt": "committed-once"}
            )

    event.listen(engines[0], "before_cursor_execute", returned_before_write)
    try:
        repo.save(stale)
        final = writer.get(original.run_id)
        assert injected == [True]
        assert final.metadata["non_retryable"] is True
        assert final.metadata["recovery"]["state"] == "manual_reconciliation_required"
        assert final.metadata["stream_tool_audit"][0]["record"]["receipt"] == "committed-once"
        assert {item.event_type for item in final.events} >= {
            "run.observation_interrupted",
            "tool.receipt_observed",
        }
    finally:
        for engine in engines:
            engine.dispose()


@pytest.mark.parametrize("second_call", [False, True])
def test_sql_stale_writer_keeps_settled_model_receipts_and_costs(tmp_path, second_call):
    url = f"sqlite:///{tmp_path / 'model-receipts.db'}"
    engines = [create_engine(url) for _ in range(2)]
    repo, writer = [
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        for engine in engines
    ]
    run = AgentRun(user_id="owner", message="original request", status="running")
    run.metadata = {
        "runtime_type": "xiaox",
        "runtime_context": {"tenant_id": "tenant"},
        "ai_cost_budget_units": 100,
        "ai_cost_units_total": 11,
    }
    try:
        repo.save(run)
        stale = writer.get(run.run_id)
        current = repo.get(run.run_id)
        first = LLMCall(
            call_id="original-request",
            model="model-a",
            prompt_tokens=10,
            completion_tokens=4,
            total_tokens=14,
            cost_units=5,
        )
        current.llm_calls.append(first)
        current.metadata.update(ai_cost_units_total=16, model_wallet_balance_units=90)
        repo.save(current)
        stale.metadata.update(context_note="late callback", model_wallet_balance_units=40)
        if second_call:
            stale.llm_calls.append(
                LLMCall(
                    call_id="another-request",
                    model="model-b",
                    prompt_tokens=3,
                    completion_tokens=6,
                    total_tokens=9,
                    cost_units=7,
                )
            )
            stale.metadata["ai_cost_units_total"] = 18
        writer.save(stale)
        saved = repo.get(run.run_id)
        assert saved.llm_calls[0] == first
        assert {call.call_id for call in saved.llm_calls} == (
            {"original-request", "another-request"} if second_call else {"original-request"}
        )
        assert saved.metadata["llm_call_count"] == 1 + second_call
        assert saved.metadata["llm_prompt_tokens_total"] == 10 + 3 * second_call
        assert saved.metadata["llm_completion_tokens_total"] == 4 + 6 * second_call
        assert saved.metadata["llm_token_total"] == 14 + 9 * second_call
        assert saved.metadata["llm_cost_units_total"] == 5 + 7 * second_call
        assert saved.metadata["ai_cost_units_total"] == 16 + 7 * second_call
        assert saved.metadata["ai_cost_budget_remaining_units"] == 84 - 7 * second_call
        assert saved.metadata["model_wallet_balance_units"] == 40
        assert saved.final_output == {}
        # Repeating a callback neither duplicates its receipt nor charges it again.
        writer.save(stale)
        repeated = repo.get(run.run_id)
        assert repeated.llm_calls == saved.llm_calls
        assert repeated.metadata == saved.metadata
    finally:
        for engine in engines:
            engine.dispose()


def test_sql_model_receipt_identity_cannot_be_rewritten(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'immutable-model-receipt.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="settled request", status="running")
    run.llm_calls = [LLMCall(call_id="settled-request", total_tokens=14, cost_units=5)]
    run.metadata["ai_cost_units_total"] = 5
    try:
        original = repo.save(run)
        conflicting = repo.get(run.run_id)
        conflicting.llm_calls[0].total_tokens = 1
        conflicting.llm_calls[0].cost_units = 0
        with pytest.raises(ValueError, match="model call receipt cannot change"):
            repo.save(conflicting)
        assert repo.get(run.run_id) == original
    finally:
        engine.dispose()


@pytest.mark.parametrize("context_change", ["turn_id", "session_row_id"])
def test_sql_model_receipts_survive_legal_context_updates(tmp_path, context_change):
    from app.application.agent_orchestrator.runtime_context import merge_runtime_context
    from app.application.agent_orchestrator.session_renewal import renew_approval_session

    url = f"sqlite:///{tmp_path / 'model-context.db'}"
    engines = [create_engine(url) for _ in range(2)]
    repo, writer = [
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        for engine in engines
    ]
    run = AgentRun(user_id="owner", message="original request", status="waiting_user")
    authorization = {
        "user_id": "owner",
        "mod_id": "mod-a",
        "account_tenant_id": "tenant",
        "account_role": "user",
        "session_row_id": 1,
    }
    run.metadata["runtime_context"] = {
        "tenant_id": "tenant",
        "turn_id": "original-turn",
        "_mod_authorization": authorization,
    }
    try:
        repo.save(run)
        stale = writer.get(run.run_id)
        current = repo.get(run.run_id)
        current.llm_calls.append(LLMCall(call_id="metered-call", total_tokens=14, cost_units=5))
        current.metadata["ai_cost_units_total"] = 5
        repo.save(current)
        if context_change == "turn_id":
            stale.metadata["runtime_context"] = merge_runtime_context(
                stale, {"turn_id": "next-turn"}
            )
        else:
            renew_approval_session(
                stale,
                principal_id="owner",
                authenticated_binding={**authorization, "session_row_id": 2},
            )
        writer.save(stale)
        saved = repo.get(run.run_id)
        assert saved.metadata["runtime_context"] == stale.metadata["runtime_context"]
        assert saved.llm_calls == current.llm_calls
        assert saved.metadata["llm_token_total"] == 14
        assert saved.metadata["ai_cost_units_total"] == 5
    finally:
        for engine in engines:
            engine.dispose()


def test_sql_redecoded_model_receipt_reuses_original_observation(tmp_path, monkeypatch):
    from app.application.agent_orchestrator.budget import refresh_ai_budget_metadata
    from app.application.agent_orchestrator.trace_model_usage import (
        ModelUsageRecorder,
        _extract_llm_calls,
        _record_llm_usage_entry,
    )

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    engine = create_engine(f"sqlite:///{tmp_path / 'redecoded-model.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    recorder = ModelUsageRecorder(_record_llm_usage_entry, refresh_ai_budget_metadata)
    run = AgentRun(user_id="owner", message="same provider request", status="running")
    trace = {
        "call_id": "same-request",
        "provider": "fixture",
        "model": "model-a",
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "total_tokens": 14,
        "cost_units": 5,
    }
    try:
        repo.save(run)
        first, repeated = repo.get(run.run_id), repo.get(run.run_id)
        recorder.append(first, _extract_llm_calls({"llm_trace": trace}))
        recorder.append(
            repeated, _extract_llm_calls({"llm_trace": {**trace, "observation": "redelivered"}})
        )
        assert first.llm_calls[0].created_at != repeated.llm_calls[0].created_at
        assert (
            first.llm_calls[0].metadata["raw_trace"] != repeated.llm_calls[0].metadata["raw_trace"]
        )
        original = repo.save(first)
        repo.save(repeated)
        saved = repo.get(run.run_id)
        assert saved.llm_calls == original.llm_calls
        assert saved.metadata["llm_call_count"] == 1
        assert saved.metadata["model_usage_entry_count"] == 1
        assert saved.metadata["model_usage_cost_units_total"] == 5
        assert saved.metadata["ai_cost_units_total"] == 5
    finally:
        engine.dispose()


def test_sql_late_model_ledger_receipt_completes_original_observation(tmp_path, monkeypatch):
    from app.application.agent_orchestrator.budget import refresh_ai_budget_metadata
    from app.application.agent_orchestrator.trace_model_usage import (
        ModelUsageRecorder,
        _extract_llm_calls,
        _record_llm_usage_entry,
    )
    from app.infrastructure.billing import model_usage

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    model_usage.set_model_wallet_balance("owner", 100)
    engine = create_engine(f"sqlite:///{tmp_path / 'late-model-ledger.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    recorder = ModelUsageRecorder(_record_llm_usage_entry, refresh_ai_budget_metadata)
    run = AgentRun(user_id="owner", message="model observation", status="running")
    run.metadata.update(model_usage_entry_count=0, model_usage_cost_units_total=0)
    trace = {
        "call_id": "recorded-later",
        "model": "model-a",
        "total_tokens": 14,
        "cost_units": 5,
    }

    def unavailable(**kwargs):
        raise ConnectionError("ledger unavailable")

    try:
        repo.save(run)
        unrecorded, late = repo.get(run.run_id), repo.get(run.run_id)
        with monkeypatch.context() as failed_ledger:
            failed_ledger.setattr(model_usage, "record_model_usage", unavailable)
            recorder.append(unrecorded, _extract_llm_calls({"llm_trace": trace}))
        original = repo.save(unrecorded).llm_calls[0]
        assert "usage_ledger" not in original.metadata
        assert unrecorded.metadata["model_usage_entry_count"] == 0
        recorder.append(late, _extract_llm_calls({"llm_trace": trace}))
        assert late.llm_calls[0].billing_status == "debited"
        repo.save(late)
        settled = repo.get(run.run_id).llm_calls[0]
        assert settled.created_at == original.created_at
        assert settled.metadata["raw_trace"] == original.metadata["raw_trace"]
        assert settled.metadata["usage_ledger"]["cost_units"] == 5
        assert settled.billing_status == "debited"
        # An old callback contributes another unrecorded observation, not another
        # paid entry, and cannot remove the settlement already committed above.
        unrecorded.llm_calls.append(LLMCall(call_id="not-recorded", total_tokens=9, cost_units=7))
        unrecorded.metadata["model_wallet_balance_units"] = 17
        repo.save(unrecorded)
        saved = repo.get(run.run_id)
        assert saved.llm_calls[0] == settled
        assert saved.metadata["llm_call_count"] == 2
        assert saved.metadata["llm_cost_units_total"] == 12
        assert saved.metadata["model_usage_entry_count"] == 1
        assert saved.metadata["model_usage_cost_units_total"] == 5
        assert saved.metadata["model_wallet_balance_units"] == 17
        assert model_usage.get_model_wallet("owner")["balance_units"] == 95
    finally:
        engine.dispose()


@pytest.mark.parametrize("field", ["usage_id", "usage_key", "cost_units"])
def test_sql_recorded_model_ledger_identity_cannot_change(tmp_path, field):
    engine = create_engine(f"sqlite:///{tmp_path / 'model-ledger-conflict.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="recorded model request", status="running")
    run.llm_calls = [
        LLMCall(
            call_id="recorded-call",
            total_tokens=14,
            cost_units=5,
            metadata={
                "usage_ledger": {
                    "usage_id": "original-usage",
                    "usage_key": "original-key",
                    "status": "recorded",
                    "cost_units": 5,
                }
            },
        )
    ]
    try:
        original = repo.save(run)
        conflicting = repo.get(run.run_id)
        conflicting.llm_calls[0].metadata["usage_ledger"][field] = (
            99 if field == "cost_units" else "other"
        )
        with pytest.raises(ValueError, match="model usage receipt cannot change"):
            repo.save(conflicting)
        assert repo.get(run.run_id) == original
    finally:
        engine.dispose()


@pytest.mark.parametrize("terminal", [False, True])
@pytest.mark.parametrize("stale_output", [False, True])
def test_sql_model_final_output_projects_all_retained_receipts(tmp_path, terminal, stale_output):
    from app.application.agent_orchestrator.budget import refresh_ai_budget_metadata
    from app.application.agent_orchestrator.trace_model_usage import ModelUsageRecorder
    from app.fastapi_routes.domains.agent.route_support import public_run_dict

    engine = create_engine(f"sqlite:///{tmp_path / 'model-output.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    recorder = ModelUsageRecorder(lambda run, call: None, refresh_ai_budget_metadata)
    run = AgentRun(user_id="owner", message="model observations", status="running")
    try:
        repo.save(run)
        first, stale = repo.get(run.run_id), repo.get(run.run_id)
        recorder.append(first, [LLMCall(call_id="first-call", total_tokens=14, cost_units=5)])
        recorder.finalize(first)
        if terminal:
            first.status = "completed"
        repo.save(first)
        recorder.append(stale, [LLMCall(call_id="second-call", total_tokens=9, cost_units=7)])
        if stale_output:
            recorder.finalize(stale)
        repo.save(stale)
        public = public_run_dict(repo.get(run.run_id))
        assert public["final_output"]["llm_calls"] == public["llm_calls"]
        assert len(public["llm_calls"]) == 2
        for key, expected in (
            ("llm_token_total", 23),
            ("llm_cost_units_total", 12),
            ("ai_cost_units_total", 12),
        ):
            assert public["final_output"][key] == public["metadata"][key] == expected
    finally:
        engine.dispose()


def test_concurrent_parent_saves_keep_child_receipts_and_reject_rebinding(tmp_path):
    import copy

    import pytest

    engine = create_engine(f"sqlite:///{tmp_path / 'handoff-parent.db'}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    parent = AgentRun(user_id="user-a", message="parent", status="running")
    parent.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    repo.save(parent)
    snapshots = [repo.get(parent.run_id), repo.get(parent.run_id)]
    barrier = threading.Barrier(2)
    receipts = {}
    for index, snapshot in enumerate(snapshots):
        child_id = f"child-{index}"
        receipt = {
            "status": "completed",
            "final_output": {"answer": index},
            "parent_task_id": parent.run_id,
            "parent_run_id": parent.run_id,
            "tenant_id": "tenant-a",
            "employee_id": f"employee-{index}",
        }
        snapshot.metadata["child_results"] = {child_id: receipt}
        receipts[child_id] = receipt

    def save(snapshot):
        independent = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        barrier.wait(timeout=10)
        independent.save(snapshot)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(save, snapshots))
        assert repo.get(parent.run_id).metadata["child_results"] == receipts
        # A stale writer cannot erase the other child's result or rewind completion.
        stale = copy.deepcopy(snapshots[0])
        stale.metadata["runtime_context"].update(
            untrusted_sources=[{"source": "tool", "text": "returned after child commit"}],
            context_summary={"system": "", "data": []},
        )
        stale.metadata["child_results"]["child-0"].update(status="running", final_output={})
        repo.save(stale)
        assert repo.get(parent.run_id).metadata["child_results"] == receipts
        for field, value in (
            ("tenant_id", "other"),
            ("parent_run_id", "other"),
            ("employee_id", "other"),
            ("final_output", {"answer": "changed"}),
        ):
            invalid = repo.get(parent.run_id)
            invalid.metadata["child_results"]["child-0"][field] = value
            with pytest.raises(ValueError, match="child result"):
                repo.save(invalid)
            assert repo.get(parent.run_id).metadata["child_results"] == receipts
    finally:
        engine.dispose()


def test_run_scopes_reads_json_projection_and_observes_saves(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'run-scopes.db'}")
    factory = sessionmaker(bind=engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    try:
        run = AgentRun(user_id="owner", message="first")
        run.metadata["task_context"] = {"task_id": "task-1"}
        run.metadata["runtime_context"] = {
            "tenant_id": "t1",
            "_mod_authorization": {"mod_id": "m1"},
        }
        repo.save(run)

        assert repo.list_run_scopes(user_id="owner") == {"task-1": [("owner", "t1", "m1")]}
        assert [item.run_id for item in repo.list_task_runs(user_id="owner", task_id="task-1")] == [
            run.run_id
        ]

        # 授权归属直接读取已提交状态，新的运行必须立即参与过滤。
        extra = AgentRun(user_id="owner", message="second")
        extra.metadata["task_context"] = {"task_id": "task-2"}
        extra.metadata["runtime_context"] = {"tenant_id": "t2"}
        repo.save(extra)
        scopes = repo.list_run_scopes(user_id="owner")
        assert scopes["task-2"] == [("owner", "t2", "")]
        assert scopes["task-1"] == [("owner", "t1", "m1")]
    finally:
        engine.dispose()


def _scope_run(user_id: str, task_id: str, mod_id: str) -> AgentRun:
    run = AgentRun(user_id=user_id, message=task_id)
    run.metadata["task_context"] = {"task_id": task_id}
    run.metadata["runtime_context"] = {
        "tenant_id": "tenant-1",
        "_mod_authorization": {"mod_id": mod_id},
    }
    return run


def _visible_scoped_task_ids(repo, user_id: str) -> list[str]:
    from types import SimpleNamespace

    from app.fastapi_routes.domains.agent.route_support import scoped_tasks

    principal = SimpleNamespace(
        user_id=user_id,
        tenant_id="tenant-1",
        mod_authorization={"mod_id": "allowed-mod"},
    )
    return [task.task_id for task in scoped_tasks(repo, principal=principal, limit=200)]


def test_scope_authority_isolated_across_databases(tmp_path) -> None:
    user_id = "scope-database-owner"
    engines = [create_engine(f"sqlite:///{tmp_path / name}") for name in ("a.db", "b.db")]
    try:
        first, second = [
            SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
            for engine in engines
        ]
        first.save(_scope_run(user_id, "safe-a", "allowed-mod"))
        second.save(_scope_run(user_id, "secret-b", "other-mod"))
        assert first.list_run_scopes(user_id=user_id) == {
            "safe-a": [(user_id, "tenant-1", "allowed-mod")]
        }
        assert second.list_run_scopes(user_id=user_id) == {
            "secret-b": [(user_id, "tenant-1", "other-mod")]
        }
        assert _visible_scoped_task_ids(second, user_id) == []
    finally:
        for engine in engines:
            engine.dispose()


def test_scope_authority_refreshes_after_a_session_commit(tmp_path) -> None:
    user_id = "scope-commit-owner"
    engine = create_engine(f"sqlite:///{tmp_path / 'commit.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    try:
        repository.save(_scope_run(user_id, "safe-old", "allowed-mod"))
        with factory() as transaction:
            repository.save_in_session(
                transaction, _scope_run(user_id, "secret-after-commit", "other-mod")
            )
            transaction.flush()
            # Another connection reads the prior committed state while this
            # transaction is still open; it must not become authority after commit.
            assert repository.list_run_scopes(user_id=user_id) == {
                "safe-old": [(user_id, "tenant-1", "allowed-mod")]
            }
            transaction.commit()
        assert _visible_scoped_task_ids(repository, user_id) == ["safe-old"]
    finally:
        engine.dispose()


@pytest.mark.parametrize("task_id", [42, True, 1e-8, "", None, 0])
def test_sql_task_query_preserves_metadata_identity(tmp_path, task_id) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'numeric-task.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        expected = str(task_id or "")
        run = _scope_run("owner", expected, "other-mod")
        run.metadata["task_context"]["task_id"] = task_id
        repo.save(run)
        assert [item.run_id for item in repo.list_task_runs(user_id="owner", task_id=expected)] == [
            run.run_id
        ]
        assert repo.list_task_runs(user_id="other-owner", task_id=expected) == []
        assert repo.list_run_scopes(user_id="owner") == (
            {expected: [("owner", "tenant-1", "other-mod")]} if expected else {}
        )
        assert repo.recent_task_refs(user_id="owner", tenant_id="tenant-1") == (
            [(run.run_id, expected, "tenant-1")] if expected else []
        )
    finally:
        engine.dispose()


def test_sql_projection_skips_malformed_payload_without_losing_valid_runs(tmp_path) -> None:
    from app.db.models.agent import AgentRunRecord

    engine = create_engine(f"sqlite:///{tmp_path / 'malformed-payload.db'}")
    factory = sessionmaker(bind=engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    try:
        valid = _scope_run("owner", "valid", "allowed-mod")
        broken = _scope_run("owner", "broken", "other-mod")
        repo.save(valid)
        repo.save(broken)
        with factory.begin() as db:
            db.get(AgentRunRecord, broken.run_id).payload_json = "{"
        assert repo.list_run_scopes(user_id="owner") == {
            "valid": [("owner", "tenant-1", "allowed-mod")]
        }
        assert [item.run_id for item in repo.list_task_runs(user_id="owner", task_id="valid")] == [
            valid.run_id
        ]
        assert repo.recent_task_refs(user_id="owner") == [(valid.run_id, "valid", "tenant-1")]
    finally:
        engine.dispose()


def test_sql_projection_preserves_existing_scope_for_nonfinite_run_data(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'nonfinite-data.db'}")
    repo = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    try:
        safe = _scope_run("owner", "safe", "allowed-mod")
        restricted = _scope_run("owner", "restricted", "other-mod")
        restricted.final_output["value"] = float("nan")
        repo.save(safe)
        repo.save(restricted)

        assert repo.get(restricted.run_id) is not None
        assert repo.list_run_scopes(user_id="owner") == {
            "safe": [("owner", "tenant-1", "allowed-mod")],
            "restricted": [("owner", "tenant-1", "other-mod")],
        }
        assert _visible_scoped_task_ids(repo, "owner") == ["safe"]
        assert [
            run.run_id for run in repo.list_task_runs(user_id="owner", task_id="restricted")
        ] == [restricted.run_id]
        assert repo.recent_task_refs(user_id="owner", tenant_id="tenant-1", limit=1) == [
            (restricted.run_id, "restricted", "tenant-1")
        ]
    finally:
        engine.dispose()
