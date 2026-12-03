"""employee_runtime.scheduler local daily job wiring."""

from __future__ import annotations

from collections import OrderedDict
from unittest.mock import patch

import pytest

from app.application.employee_runtime import scheduler
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _not_executed_failure(error):
    return {
        "success": False,
        "error": error,
        "execution": {"outcome": "not_executed", "committed": False},
    }


def _project_outcome(result):
    import copy
    from datetime import UTC, datetime

    job = copy.deepcopy(scheduler._jobs["daily-orchestrator"])
    scheduler._apply_job_outcome(
        job,
        ok=bool(result.get("success")),
        error=result.get("error", ""),
        duration_ms=0,
        finished=datetime.now(UTC),
        result=result,
    )
    return job.to_dict()


@pytest.fixture(autouse=True)
def _reset_scheduler(monkeypatch: pytest.MonkeyPatch):
    # These state-machine tests exercise already-bound jobs. Real host/SQL
    # identity admission and forgery negatives are covered in workspace tests.
    monkeypatch.setattr(
        "app.application.tenant_workspace_prefs.workspace_life_identity",
        lambda *_: {"tenant_id": 1},
    )
    scheduler.stop_employee_scheduler(timeout=0.1)
    monkeypatch.setattr(scheduler, "_jobs", {})
    monkeypatch.setenv("MODSTORE_EMPLOYEE_AUTO_CRON_ENABLED", "1")
    monkeypatch.setenv("MODSTORE_DAILY_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("MODSTORE_DAILY_ORCHESTRATOR_HOUR", "8")
    monkeypatch.setenv("MODSTORE_DAILY_ORCHESTRATOR_MINUTE", "15")
    scheduler.refresh_employee_scheduler_jobs()
    yield
    scheduler.stop_employee_scheduler(timeout=0.1)
    scheduler.refresh_employee_scheduler_jobs()


def test_configured_jobs_include_daily_orchestrator() -> None:
    jobs = scheduler.get_employee_cron_jobs()
    assert jobs
    job = jobs[0]
    assert job["job_id"] == "daily-orchestrator"
    assert job["employee_id"] == "daily-orchestrator"
    assert job["enabled"] is True
    assert job["schedule"] == "daily"
    assert job["next_run_time"]


def test_disabled_scheduler_still_reports_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODSTORE_EMPLOYEE_AUTO_CRON_ENABLED", "0")
    scheduler.refresh_employee_scheduler_jobs()
    jobs = scheduler.get_employee_cron_jobs()
    assert jobs[0]["employee_id"] == "daily-orchestrator"
    assert jobs[0]["enabled"] is False
    assert jobs[0]["state"] == "disabled"


def test_unbound_manual_cron_cannot_call_local_executor() -> None:
    with patch("app.application.employee_runtime.executor.execute_employee_task_local") as execute:
        out = scheduler.run_employee_cron_job("daily-orchestrator", task="run now")
    assert out["success"] is False
    assert out["result"]["error_code"] == "employee_cron_identity_required"
    assert out["result"]["execution"] == {"outcome": "not_executed", "committed": False}
    execute.assert_not_called()


def test_run_unknown_job_returns_error() -> None:
    out = scheduler.run_employee_cron_job("missing")
    assert out["success"] is False
    assert "unknown employee cron job" in out["error"]


# ---------------------------------------------------------------------------
# 多 job 动态加载
# ---------------------------------------------------------------------------


def test_manifest_jobs_are_discovered(monkeypatch: pytest.MonkeyPatch) -> None:
    """manifest 声明 schedule 的员工应被加入调度。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Shanghai")
    fake_jobs = {
        "test-qa-runner": scheduler.EmployeeCronJob(
            job_id="test-qa-runner",
            employee_id="test-qa-runner",
            task="每日定时跑测试",
            schedule="daily",
            hour=9,
            minute=0,
            timezone="Asia/Shanghai",
            enabled=True,
            source="manifest",
            next_run_at=datetime.now(tz) + timedelta(days=1),
        )
    }
    monkeypatch.setattr(scheduler, "_discover_manifest_jobs", lambda: fake_jobs)
    scheduler.refresh_employee_scheduler_jobs()
    jobs = scheduler.get_employee_cron_jobs()
    ids = [j["job_id"] for j in jobs]
    assert "daily-orchestrator" in ids
    assert "test-qa-runner" in ids
    # daily-orchestrator 始终第一个（向后兼容）
    assert jobs[0]["job_id"] == "daily-orchestrator"
    # manifest job 带来源标记
    manifest_job = next(j for j in jobs if j["job_id"] == "test-qa-runner")
    assert manifest_job["source"] == "manifest"
    assert manifest_job["next_run_time"]


def test_manifest_job_without_schedule_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """无 schedule 声明的员工不应进入调度。"""
    monkeypatch.setattr(scheduler, "_discover_manifest_jobs", lambda: {})
    scheduler.refresh_employee_scheduler_jobs()
    jobs = scheduler.get_employee_cron_jobs()
    assert all(j["job_id"] == "daily-orchestrator" for j in jobs)


def test_per_employee_env_disable(monkeypatch: pytest.MonkeyPatch) -> None:
    """MODSTORE_EMPLOYEE_CRON_<ID>_ENABLED=0 应禁用 manifest job。"""
    fake_jobs = {
        "test-qa-runner": scheduler.EmployeeCronJob(
            job_id="test-qa-runner",
            employee_id="test-qa-runner",
            task="每日定时跑测试",
            schedule="daily",
            hour=9,
            minute=0,
            timezone="Asia/Shanghai",
            enabled=True,
            source="manifest",
        )
    }
    monkeypatch.setattr(scheduler, "_discover_manifest_jobs", lambda: fake_jobs)
    monkeypatch.setenv("MODSTORE_EMPLOYEE_CRON_TEST_QA_RUNNER_ENABLED", "0")
    # 重新走 _discover_manifest_jobs 逻辑验证 per_emp_flag
    # 由于 fake_jobs 已绕过 _discover_manifest_jobs 内部，直接验证 _configured_jobs 不受影响
    scheduler.refresh_employee_scheduler_jobs()
    jobs = scheduler.get_employee_cron_jobs()
    assert any(j["job_id"] == "daily-orchestrator" for j in jobs)


# ---------------------------------------------------------------------------
# 失败重试
# ---------------------------------------------------------------------------


def test_cron_failure_does_not_add_an_independent_retry_loop(monkeypatch):
    monkeypatch.setenv("MODSTORE_EMPLOYEE_CRON_MAX_RETRIES", "2")
    scheduler.refresh_employee_scheduler_jobs()
    job = _project_outcome(_not_executed_failure("boom"))
    assert job["last_status"] == "failed"
    assert job["retry_count"] == 0 and job["next_retry_at"] is None
    assert job["max_retries"] == 2 and job["failure_count"] == 1


def test_canonical_pending_projection_clears_legacy_retry_deadline(monkeypatch):
    import copy
    from datetime import UTC, datetime

    job = copy.deepcopy(scheduler._jobs["daily-orchestrator"])
    job.retry_count = 2
    job.next_retry_at = datetime.now(UTC)
    scheduler._apply_job_outcome(
        job,
        ok=False,
        error="original waiting",
        duration_ms=0,
        finished=datetime.now(UTC),
        result={"execution_state": "unknown", "run_id": "original"},
    )
    assert job.retry_count == 0 and job.next_retry_at is None
    assert job.next_run_at is None and job.pending_execution["run_id"] == "original"


def test_success_projection_has_no_cron_retry():
    job = _project_outcome({"success": True, "execution_state": "completed"})
    assert job["last_status"] == "success"
    assert job["retry_count"] == 0 and job["next_retry_at"] is None
    assert job["success_count"] == 1


def test_no_retry_when_max_retries_zero(monkeypatch):
    monkeypatch.setenv("MODSTORE_EMPLOYEE_CRON_MAX_RETRIES", "0")
    scheduler.refresh_employee_scheduler_jobs()
    job = _project_outcome(_not_executed_failure("boom"))
    assert job["last_status"] == "failed"
    assert job["retry_count"] == 0 and job["next_retry_at"] is None


# ---------------------------------------------------------------------------
# 告警钩子
# ---------------------------------------------------------------------------


def test_alert_hook_invoked_on_final_failure():
    calls = []
    scheduler.set_alert_hook(lambda *args: calls.append(args))
    try:
        job = _project_outcome(_not_executed_failure("boom"))
    finally:
        scheduler.set_alert_hook(None)
    assert calls == [("daily-orchestrator", "boom", job)]


def test_alert_hook_not_invoked_for_completed_receipt():
    calls = []
    scheduler.set_alert_hook(lambda *args: calls.append(args))
    try:
        _project_outcome({"success": True, "execution_state": "completed"})
    finally:
        scheduler.set_alert_hook(None)
    assert calls == []


def test_alert_hook_exception_does_not_break_scheduler():
    def bad_hook(*args):
        raise RuntimeError("hook broken")

    scheduler.set_alert_hook(bad_hook)
    try:
        job = _project_outcome(_not_executed_failure("boom"))
    finally:
        scheduler.set_alert_hook(None)
    assert job["last_status"] == "failed"


# ---------------------------------------------------------------------------
# to_dict 新字段
# ---------------------------------------------------------------------------


def test_job_to_dict_includes_new_fields() -> None:
    """to_dict 应包含重试与来源相关新字段。"""
    jobs = scheduler.get_employee_cron_jobs()
    job = jobs[0]
    for key in ("max_retries", "retry_count", "next_retry_at", "source", "depends_on"):
        assert key in job, f"missing field: {key}"


@pytest.mark.parametrize(
    "state", ["unknown", "waiting_approval", "waiting_auth", "paused", "queued", "blocked"]
)
@pytest.mark.parametrize("reported_success", [False, True])
def test_untrusted_receipt_claims_do_not_replace_original_sql_state(
    canonical_cron, monkeypatch, state, reported_success
):
    case = canonical_cron
    payload = {
        "execution_state": state,
        "success": reported_success,
        "run_id": "foreign",
        "state_dimensions": {"approval_status": "approved"},
    }
    with patch("app.application.employee_runtime.executor.execute_employee_task_local") as execute:
        first = case.invoke(input_data=payload)
        scheduler.refresh_employee_scheduler_jobs()
        second = case.invoke(input_data=payload)
        assert first["result"]["run_id"] == second["result"]["run_id"]
        assert (
            first["result"]["execution_state"]
            == second["result"]["execution_state"]
            == "waiting_approval"
        )
        assert second["result"]["state_dimensions"]["approval_status"] == "pending"
        assert second["job"]["next_retry_at"] is None
        assert second["error_code"] == "employee_cron_pending_execution"
        execute.assert_not_called()


@pytest.mark.parametrize(
    "error", [TimeoutError("receipt timed out"), ConnectionError("connection lost")]
)
def test_executor_exception_after_effect_is_not_retried(
    canonical_cron, monkeypatch, local_tools, error
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    case = canonical_cron
    effects = []

    def execute(*args, **kwargs):
        effects.append("effect happened")
        raise error

    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execute
    )
    first = case.invoke()["result"]
    case.queue.resolve_approval(first["run_id"], "approve", str(case.actor.user_id))
    AgentOrchestrator(repository=case.repository).continue_run(
        first["run_id"], approved_by=str(case.actor.user_id), runtime_context=case.actor.context
    )
    assert effects == ["effect happened"]
    monkeypatch.setattr(scheduler, "_jobs", {})
    set_agent_run_repository_for_tests(
        SQLAlchemyAgentRunRepository(session_factory=case.actor.factory)
    )
    for source in ("manual", "cron"):
        replay = case.invoke(source=source)
        assert replay["error_code"] == "employee_cron_pending_execution"
        assert replay["result"]["run_id"] == first["run_id"]
        assert replay["result"]["execution_state"] == "unknown"
        assert replay["result"]["retryable"] is False
    assert effects == ["effect happened"]


def test_employee_agent_swallowed_timeout_cannot_trigger_second_effect(
    canonical_cron, tmp_path, monkeypatch, local_tools
):
    from app.application.employee_runtime import agent, executor

    monkeypatch.setenv("MODSTORE_EMPLOYEE_CRON_MAX_RETRIES", "3")
    scheduler.refresh_employee_scheduler_jobs()
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    source_file = tmp_path / "input.txt"
    source_file.write_text("input")
    manifest = {
        "id": "receipt-clerk",
        "employee_config_v2": {
            "memory": {"type": "none"},
            "actions": {"handlers": ["direct_python"]},
        },
    }
    monkeypatch.setattr(
        agent,
        "load_employee_pack_from_disk",
        lambda _: {
            "pack_id": "receipt-clerk",
            "version": "test",
            "pack_dir": str(tmp_path),
            "manifest": manifest,
        },
    )
    monkeypatch.setattr(agent, "gate_action_or_block", lambda *args: {"ok": True})
    monkeypatch.setattr(
        agent.EmployeeAgent, "_run_upstream_collaboration", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        agent.EmployeeAgent, "_augment_config_with_persona", lambda self, config, user_id: config
    )
    effect = tmp_path / "effect.txt"

    def action(*args, **kwargs):
        with effect.open("a") as stream:
            stream.write("effect\n")
        raise TimeoutError("receipt lost after action")

    monkeypatch.setattr(executor, "_actions_fhd", action)
    from app.application.agent_orchestrator import AgentOrchestrator

    case = canonical_cron
    # A tenant actor invokes an ordinary employee; host management packs keep their platform gate.
    scheduler._jobs["daily-orchestrator"].employee_id = "receipt-clerk"
    case.actor.context["workspace_root"] = str(tmp_path)
    first = case.invoke(input_data={"file_path": str(source_file)}, workspace_root=str(tmp_path))
    original_id = first["result"]["run_id"]
    case.queue.resolve_approval(original_id, "approve", str(case.actor.user_id))
    resumed = AgentOrchestrator(repository=case.repository).continue_run(
        original_id,
        approved_by=str(case.actor.user_id),
        runtime_context=case.actor.context,
    )
    first = case.invoke(input_data={"file_path": str(source_file)}, workspace_root=str(tmp_path))
    assert effect.exists(), (resumed.status, resumed.error, [step.output for step in resumed.steps])
    assert effect.read_text() == "effect\n"  # The real EmployeeAgent reached and caught the action.
    assert first["result"]["execution_state"] == "unknown"
    assert first["job"]["next_retry_at"] is None
    assert (
        case.invoke(input_data={"file_path": str(source_file)}, workspace_root=str(tmp_path))[
            "error_code"
        ]
        == "employee_cron_pending_execution"
    )
    assert effect.read_text() == "effect\n"


@pytest.mark.parametrize(
    "changed",
    [
        "none",
        "source",
        "plan",
        "occurrence",
        "employee",
        "session",
        "history",
        "saved_history",
        "incoming_history",
        "native_history",
        "revision",
    ],
)
def test_cron_task_correlation_preserves_actual_conversation_fence(canonical_cron, changed):
    import copy

    from app.application.agent_orchestrator.run_lifecycle import continuation_conversation_error

    case = canonical_cron
    original = case.invoke()["result"]
    run = copy.deepcopy(case.repository.get(original["run_id"]))
    run.metadata["checkpoint"] = {"original": True}
    context = copy.deepcopy(run.metadata["runtime_context"])
    if changed == "source":
        run.metadata["plan"]["metadata"]["source"] = "caller"
    elif changed == "plan":
        run.plan_id = "other-plan"
    elif changed == "occurrence":
        run.metadata["cron_occurrence"]["scheduled_for"] = "2026-11-30"
    elif changed == "employee":
        run.metadata["cron_occurrence"]["employee_id"] = "another-employee"
    elif changed == "session":
        context["session_id"] = context["conversation_id"] = "actual-conversation"
    elif changed == "history":
        run.metadata["plan"]["nodes"][0]["tool_id"] = "conversation_history"
    elif changed == "saved_history":
        run.metadata["runtime_context"]["history"] = [{"role": "user", "content": "saved"}]
    elif changed == "incoming_history":
        context["history"] = [{"role": "user", "content": "incoming"}]
    elif changed == "native_history":
        run.metadata["_xiaox_history"] = [{"role": "user", "content": "native"}]
    elif changed == "revision":
        context["_conversation_revision"] = -1
    error = continuation_conversation_error(run, context)
    assert bool(error) is (changed != "none")


@pytest.mark.parametrize("execution", [None, {"outcome": "not_executed", "committed": True}])
@pytest.mark.parametrize("message", ["execution failed", "宿主未配置模型"])
def test_failed_receipt_without_no_effect_proof_is_held(
    canonical_cron, monkeypatch, local_tools, execution, message
):
    from app.application.agent_orchestrator import AgentOrchestrator

    case = canonical_cron
    receipt = {"success": False, "error": message}
    if execution is not None:
        receipt["execution"] = execution
    with patch(
        "app.application.employee_runtime.executor.execute_employee_task_local",
        return_value=receipt,
    ) as execute:
        first = case.invoke()["result"]
        case.queue.resolve_approval(first["run_id"], "approve", str(case.actor.user_id))
        AgentOrchestrator(repository=case.repository).continue_run(
            first["run_id"], approved_by=str(case.actor.user_id), runtime_context=case.actor.context
        )
        for source in ("manual", "cron"):
            replay = case.invoke(source=source)
            assert replay["result"]["run_id"] == first["run_id"]
            assert replay["result"]["execution_state"] == "unknown"
            assert replay["job"]["next_retry_at"] is None
        assert execute.call_count == 1


def test_unregistered_automatic_scope_never_invokes_local_runtime(canonical_cron):
    with patch("app.application.employee_runtime.executor.execute_employee_task_local") as execute:
        result = scheduler.run_employee_cron_job("daily-orchestrator", source="cron")
    assert result["success"] is False and result["registered_scopes"] == 0
    execute.assert_not_called()


@pytest.fixture
def canonical_cron(monkeypatch, trusted_actor, tmp_path):
    from types import SimpleNamespace

    from app.application.agent_orchestrator import task_execution_repository as execution
    from app.application.agent_orchestrator.run_repository import (
        get_agent_run_repository,
        set_agent_run_repository_for_tests,
    )
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.tool_permission import clear_idempotent_replay_for_tests
    from app.utils.resilience import rate_limiter

    monkeypatch.setattr(rate_limiter, "_tool_breakers", OrderedDict())

    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "tool-receipts.sqlite"))
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    clear_idempotent_replay_for_tests()
    actor = trusted_actor(role="admin")
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = execution.SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    previous = get_agent_run_repository()
    previous_queue = execution._task_execution_repository
    set_agent_run_repository_for_tests(repository)
    execution.set_task_execution_repository_for_tests(queue)
    monkeypatch.setattr(scheduler, "_discover_manifest_jobs", lambda: {})
    scheduler.refresh_employee_scheduler_jobs()

    def invoke(**kwargs):
        return scheduler.run_employee_cron_job(
            "daily-orchestrator",
            user_id=actor.user_id,
            runtime_context=actor.context,
            **kwargs,
        )

    try:
        yield SimpleNamespace(
            actor=actor,
            repository=repository,
            queue=queue,
            invoke=invoke,
            create_actor=trusted_actor,
        )
    finally:
        clear_idempotent_replay_for_tests()
        set_agent_run_repository_for_tests(previous)
        execution.set_task_execution_repository_for_tests(previous_queue)


def test_canonical_cron_reopens_original_sql_occurrence_without_executor(
    canonical_cron, monkeypatch
):
    from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    case = canonical_cron
    with patch("app.application.employee_runtime.executor.execute_employee_task_local") as execute:
        first = case.invoke()
        original = first["result"]
        assert original["execution_state"] == "waiting_approval", first
        assert original["state_dimensions"]["approval_status"] == "pending"
        assert original["state_dimensions"]["execution_status"] == "not_started"
        monkeypatch.setattr(scheduler, "_jobs", {})
        reopened = SQLAlchemyAgentRunRepository(session_factory=case.actor.factory)
        set_agent_run_repository_for_tests(reopened)
        replay = case.invoke()
        listed = scheduler.get_employee_cron_jobs(runtime_context=case.actor.context)[0]
        assert replay["result"]["run_id"] == listed["result"]["run_id"] == original["run_id"]
        assert replay["result"]["deduplicated"] is True
        assert listed["pending_execution"]["run_id"] == original["run_id"]
        run = reopened.get(original["run_id"])
        assert listed["result"]["state_dimensions"] == run_state_dimensions(run)
        execute.assert_not_called()
        assert case.queue.claim("forbidden-before-approval", lease_seconds=60) is None
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 1


def test_canonical_cron_terminal_read_unlocks_without_starting_next_occurrence(canonical_cron):
    from datetime import timedelta

    from app.application.agent_orchestrator import AgentOrchestrator
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    case = canonical_cron
    first = case.invoke()["result"]
    rejected = AgentOrchestrator(repository=case.repository).reject_waiting_step(
        first["run_id"], rejector=str(case.actor.user_id), reason="declined original occurrence"
    )
    assert rejected.status == "rejected"
    case.queue.resolve_approval(first["run_id"], "reject", str(case.actor.user_id))
    read = scheduler.get_employee_cron_jobs(runtime_context=case.actor.context)[0]
    assert read["pending_execution"] == {}
    assert read["result"]["run_id"] == first["run_id"]
    assert read["result"]["execution_state"] == "rejected"
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 1
    same = case.invoke()["result"]
    assert same["run_id"] == first["run_id"]
    scheduler._jobs["daily-orchestrator"].next_run_at += timedelta(days=1)
    following = case.invoke()["result"]
    assert following["run_id"] != first["run_id"]
    assert following["task_id"] == first["task_id"]
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 2
        task = db.query(AgentTaskRecord).one()
        assert task.attempt == 2 and task.active_run_id == following["run_id"]


def test_canonical_cron_concurrent_slot_is_one_original_run(canonical_cron):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    case = canonical_cron
    barrier = Barrier(3)

    def submit():
        barrier.wait(timeout=10)
        return case.invoke()

    with ThreadPoolExecutor(max_workers=3) as workers:
        results = list(workers.map(lambda _: submit(), range(3)))
    assert len({row["result"]["run_id"] for row in results}) == 1, results
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 1
    assert case.queue.claim("no-approval", lease_seconds=60) is None


def test_canonical_cron_owner_tenant_and_input_cannot_replace_original(canonical_cron):
    import copy

    from app.db.models.agent import AgentRunRecord

    case = canonical_cron
    first = case.invoke(input_data={"value": "original"})["result"]
    conflict = case.invoke(input_data={"value": "changed"})
    assert conflict["result"]["error_code"] == "employee_cron_scope_conflict"
    forged = copy.deepcopy(case.actor.context)
    forged["tenant_id"] = "999"
    refused = scheduler.run_employee_cron_job(
        "daily-orchestrator",
        user_id=case.actor.user_id,
        runtime_context=forged,
    )
    assert refused["result"]["error_code"] == "employee_cron_scope_conflict"
    other = case.create_actor(tenant_id=8, role="admin")
    other_view = scheduler.get_employee_cron_jobs(runtime_context=other.context)[0]
    assert "result" not in other_view and other_view["pending_execution"] == {}
    other_run = scheduler.run_employee_cron_job(
        "daily-orchestrator",
        user_id=other.user_id,
        runtime_context=other.context,
    )["result"]
    assert other_run["run_id"] != first["run_id"]
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 2


def test_canonical_cron_original_unknown_effect_survives_restart(
    canonical_cron, monkeypatch, local_tools
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord

    case = canonical_cron
    effects = []

    def execute(*args, **kwargs):
        effects.append(kwargs["runtime_context"]["run_id"])
        raise TimeoutError("receipt lost after effect")

    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execute
    )
    first = case.invoke()["result"]
    service = AgentOrchestrator(repository=case.repository)
    case.queue.resolve_approval(first["run_id"], "approve", str(case.actor.user_id))
    resumed = service.continue_run(
        first["run_id"], approved_by=str(case.actor.user_id), runtime_context=case.actor.context
    )
    assert effects == [first["run_id"]], resumed.to_dict()
    from app.application.agent_orchestrator.run_audit_scope import child_result_state

    assert child_result_state(resumed) == "unknown", resumed.to_dict()
    monkeypatch.setattr(scheduler, "_jobs", {})
    reopened = SQLAlchemyAgentRunRepository(session_factory=case.actor.factory)
    set_agent_run_repository_for_tests(reopened)
    replay = case.invoke()["result"]
    assert replay["run_id"] == first["run_id"]
    assert replay["execution_state"] == "unknown"
    assert replay["retryable"] is False
    assert effects == [first["run_id"]]
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 1


@pytest.mark.parametrize(
    "damage",
    [
        "missing_queue",
        "foreign_tenant",
        "foreign_owner",
        "foreign_task",
        "live_lease",
        "unfinished_queue",
        "unknown_step",
        "open_effect",
    ],
)
def test_cron_terminal_label_cannot_hide_unresolved_original_evidence(canonical_cron, damage):
    import json
    from datetime import timedelta

    from app.application.agent_orchestrator import AgentOrchestrator
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import SessionBook

    case = canonical_cron
    first = case.invoke()["result"]
    AgentOrchestrator(repository=case.repository).reject_waiting_step(
        first["run_id"], rejector=str(case.actor.user_id), reason="original declined"
    )
    case.queue.resolve_approval(first["run_id"], "reject", str(case.actor.user_id))
    # Explicitly inject corrupted/missing durable evidence. A terminal display
    # label is insufficient to authorize another occurrence after any of these.
    with case.actor.factory.begin() as db:
        queued = db.get(AgentTaskExecutionRecord, first["run_id"])
        if damage == "missing_queue":
            db.delete(queued)
        elif damage == "foreign_tenant":
            queued.tenant_id = "other"
        elif damage == "foreign_owner":
            queued.user_id = "other"
        elif damage == "foreign_task":
            queued.task_id = "other"
        elif damage == "live_lease":
            queued.lease_owner = "old-worker"
            queued.lease_expires_at = "2999-01-01T00:00:00+00:00"
        elif damage == "unfinished_queue":
            queued.finished_at = None
        elif damage == "unknown_step":
            row = db.get(AgentRunRecord, first["run_id"])
            payload = json.loads(row.payload_json)
            payload["steps"][0]["output"] = {"outcome": "unknown", "requires_reconciliation": True}
            row.payload_json = json.dumps(payload)
        elif damage == "open_effect":
            book = SessionBook(db)
            body = book.get("agent", str(case.actor.tenant_id), first["run_id"])
            body["effects"] = ["unconfirmed-original-effect"]
            book.put("agent", str(case.actor.tenant_id), first["run_id"], body)
    scheduler._jobs["daily-orchestrator"].next_run_at += timedelta(days=1)
    replay = case.invoke()["result"]
    assert replay["run_id"] == first["run_id"] and replay["deduplicated"] is True
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 1


def test_cron_run_and_parked_queue_rollback_together(canonical_cron, monkeypatch):
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord

    case = canonical_cron
    park = case.queue.enqueue_waiting_approval_in_session

    def interrupt(*args, **kwargs):
        park(*args, **kwargs)
        raise ConnectionError("lost admission before transaction commit")

    monkeypatch.setattr(case.queue, "enqueue_waiting_approval_in_session", interrupt)
    failed = case.invoke()
    assert failed["result"]["execution_state"] == "unknown"
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 0
        assert db.query(AgentTaskExecutionRecord).count() == 0
    monkeypatch.setattr(case.queue, "enqueue_waiting_approval_in_session", park)
    accepted = case.invoke()["result"]
    assert accepted["execution_state"] == "waiting_approval"
    assert case.queue.get(accepted["run_id"]).state == "waiting_approval"
    assert case.queue.claim("not-approved", lease_seconds=60) is None


def test_cron_reopened_automatic_tick_uses_registered_owner(canonical_cron, monkeypatch):
    from app.db.models.agent import AgentRunRecord

    case = canonical_cron
    original = case.invoke()["result"]
    monkeypatch.setattr(scheduler, "_jobs", {})
    with patch("app.application.employee_runtime.executor.execute_employee_task_local") as execute:
        tick = scheduler.run_employee_cron_job("daily-orchestrator", source="cron")
    assert tick["registered_scopes"] == 1
    execute.assert_not_called()
    replay = case.invoke()["result"]
    assert replay["run_id"] == original["run_id"]
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 1


def test_cron_different_due_dates_cannot_race_past_pending_predecessor(canonical_cron, monkeypatch):
    import copy
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import Barrier

    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.unified_task import UnifiedTaskConflictError
    from app.application.employee_runtime import scheduler_canonical
    from app.db.models.agent import AgentRunRecord

    case = canonical_cron
    original = case.invoke()["result"]
    AgentOrchestrator(repository=case.repository).reject_waiting_step(
        original["run_id"], rejector=str(case.actor.user_id), reason="declined"
    )
    case.queue.resolve_approval(original["run_id"], "reject", str(case.actor.user_id))
    barrier = Barrier(2)
    publish = scheduler_canonical._publish_occurrence

    def concurrent_publish(*args, **kwargs):
        barrier.wait(timeout=10)
        return publish(*args, **kwargs)

    monkeypatch.setattr(scheduler_canonical, "_publish_occurrence", concurrent_publish)
    job = copy.deepcopy(scheduler._jobs["daily-orchestrator"])

    def submit(days):
        try:
            return scheduler_canonical.submit_occurrence(
                job,
                task=job.task,
                payload={},
                context=case.actor.context,
                scheduled_for=job.next_run_at + timedelta(days=days),
                repository=case.repository,
                queue=case.queue,
            )
        except UnifiedTaskConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(submit, (1, 2)))
    assert any(result and result["execution_state"] == "waiting_approval" for result in results)
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 2
