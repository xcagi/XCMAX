"""Legacy persisted workspace hints cannot survive real run resumption."""

import hashlib
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_repository import (
    get_agent_run_repository,
    set_agent_run_repository_for_tests,
)
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.employee_runtime.task_continuity import ledger_path
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from tests.fixtures.backend_ci_isolation import provision_native_checkpoint_schema
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.mark.parametrize("has_plan", [False, True])
def test_sqlite_legacy_run_resume_uses_server_workspace(
    tmp_path, monkeypatch, trusted_actor, has_plan
):
    actor = trusted_actor(user_id=17, role="admin")
    server = tmp_path / "server"
    outside = tmp_path / "outside"
    server.mkdir()
    outside.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(server))
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    mods = tmp_path / "mods"
    pack = mods / "_employees" / "clerk"
    pack.mkdir(parents=True)
    (pack / "manifest.json").write_text(
        json.dumps(
            {
                "id": "clerk",
                "version": "1",
                "employee_config_v2": {"actions": {"handlers": ["echo"]}, "tools": []},
            }
        )
    )
    monkeypatch.setenv("XCAGI_MODS_ROOT", str(mods))
    # The isolated employee worker reopens the host SQL ledger from DATABASE_URL;
    # its parent task must share that database with the real actor/session rows.
    engine = actor.factory.kw["bind"]
    database_url = str(engine.url)
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    run = AgentRun(
        user_id="17",
        message="resume legacy task",
        status="waiting_user",
        steps=[
            AgentStep(
                node_id="employee",
                tool_id="employee",
                action="execute",
                status="waiting_user",
                params={
                    "employee_id": "clerk",
                    "task": "resume legacy continuity",
                    "continuity_action": "resume",
                    "task_id": "task_legacy",
                    "goal": "verify persisted root boundary",
                    "workspace_root": str(outside),
                    "_runtime_context": {"workspace_root": str(outside)},
                    "input": {"workspace_root": str(outside), "continuity_action": "resume"},
                },
            )
        ],
        metadata={"runtime_context": {**actor.context, "workspace_root": str(outside)}},
    )
    if has_plan:
        step = run.steps[0]
        plan = PlanGraph(
            plan_id="legacy-workspace-plan",
            intent="employee",
            todo_steps=[],
            nodes=[
                WorkflowNode(
                    node_id=step.node_id,
                    tool_id=step.tool_id,
                    action=step.action,
                    params=step.params,
                    risk=step.risk,
                    idempotent=step.idempotent,
                )
            ],
        )
        AgentOrchestrator(repository=repository)._apply_plan(run, plan)
        run.status = "waiting_user"
        run.steps[0].status = "waiting_user"
    repository.save(run)
    provision_native_checkpoint_schema(engine)
    engine.dispose()
    # Reopen the database: this is not a reference to a previously mutated run.
    fresh_engine = create_engine(database_url)
    fresh = SQLAlchemyAgentRunRepository(
        session_factory=sessionmaker(bind=fresh_engine), auto_create=False
    )
    stored = fresh.get(run.run_id)
    assert stored.metadata["runtime_context"]["workspace_root"] == str(outside)
    assert stored.steps[0].params["_runtime_context"]["workspace_root"] == str(outside)
    previous = get_agent_run_repository()
    set_agent_run_repository_for_tests(fresh)
    try:
        finished = AgentOrchestrator(repository=fresh).continue_run(
            run.run_id, approved_by="17", runtime_context={"workspace_root": str(outside)}
        )
        if not has_plan:
            assert finished.status == "blocked"
            assert not finished.tool_calls
            assert not ledger_path(server).exists()
            assert list(outside.iterdir()) == []
            return
        assert finished.status != "completed", finished.to_dict()
        assert len(finished.tool_calls) == 1
        receipt = finished.tool_calls[0].output
        assert receipt["success"] is False
        assert receipt["data"]["error_code"] == "legacy_continuity_reconciliation_required"
        assert receipt["data"]["requires_reconciliation"] is True
        assert not ledger_path(server).exists()
        assert list(outside.iterdir()) == []
        assert fresh.get(run.run_id).status == finished.status
        frozen = finished.tool_calls[0].metadata["verification_contract"]
        assert (
            frozen["workspace_sha256"] == hashlib.sha256(str(server.resolve()).encode()).hexdigest()
        )
        assert finished.metadata["runtime_context"]["workspace_root"] == str(outside)
    finally:
        set_agent_run_repository_for_tests(previous)
        fresh_engine.dispose()
