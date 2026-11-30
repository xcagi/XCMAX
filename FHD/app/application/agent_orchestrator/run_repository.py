from __future__ import annotations

import copy
import logging
import os
import threading
from collections.abc import Callable
from typing import Protocol, cast

from app.application.agent_orchestrator.run_models import (
    AgentRun,
    RunContextScope,
    RunEvent,
    utc_now_iso,
)
from app.application.agent_orchestrator.run_sql_repository import (
    SQLAlchemyAgentRunRepository,
)
from app.application.agent_orchestrator.task_models import (
    AgentTask,
    TaskControlAction,
    TaskControlCommand,
    TaskControlStatus,
    mod_id_of_run,
    task_from_run,
    tenant_id_of_run,
)
from app.domain.task_lifecycle.adapters import LegacyTransitionError, assert_legacy_transition
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


class AgentRunRepository(Protocol):
    def create_task_run(
        self, run: AgentRun, *, initial_only: bool = True
    ) -> tuple[AgentRun, bool]: ...

    def save(self, run: AgentRun) -> AgentRun: ...

    def save_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool: ...

    def commit_plan_revision(
        self,
        run: AgentRun,
        previous: AgentRun,
        *,
        parent: AgentRun | None = None,
        parent_previous: AgentRun | None = None,
    ) -> bool: ...

    def save_stream_interruption_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool: ...

    def save_control_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool: ...

    def save_stream_tool_audit_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool: ...

    def get(self, run_id: str) -> AgentRun | None: ...

    def list_recent(
        self,
        *,
        user_id: str | None = None,
        limit: int = 50,
        tenant_id: str | None = None,
        mod_id: str | None = None,
        matches: Callable[[AgentRun], bool] | None = None,
        runtime_scope: RunContextScope | None = None,
        status: str | None = None,
    ) -> list[AgentRun]: ...

    def list_task_runs(self, *, user_id: str, task_id: str) -> list[AgentRun]: ...

    def list_task_runs_for_user(self, *, user_id: str) -> list[AgentRun]: ...

    def list_run_scopes(self, *, user_id: str) -> dict[str, list[tuple[str, str, str]]]: ...

    def storage_identity(self) -> object: ...

    def recent_task_refs(
        self, *, user_id: str | None = None, tenant_id: str | None = None, limit: int = 200
    ) -> list[tuple[str, str, str]]: ...

    def task_keys(self, *, user_id: str) -> set[tuple[str, str]]: ...

    def save_task(self, task: AgentTask) -> AgentTask: ...

    def get_task(
        self, *, user_id: str, task_id: str, tenant_id: str | None = None
    ) -> AgentTask | None: ...

    def list_tasks(
        self,
        *,
        user_id: str,
        tenant_id: str | None = None,
        limit: int = 50,
        include_archived: bool = False,
        offset: int = 0,
    ) -> list[AgentTask]: ...

    def archive_task(
        self,
        *,
        user_id: str,
        task_id: str,
        archived_at: str,
        tenant_id: str | None = None,
    ) -> AgentTask | None: ...

    def request_task_control(
        self, run_id: str, action: str, *, requested_by: str = ""
    ) -> TaskControlCommand: ...

    def latest_task_control(self, run_id: str) -> TaskControlCommand | None: ...

    def mark_task_control(
        self, command_id: str, status: str, *, applied_at: str = ""
    ) -> TaskControlCommand | None: ...

    def list_events(self, run_id: str, *, after_event_id: str | None = None) -> list[RunEvent]: ...

    def clear(self) -> None: ...


class InMemoryAgentRunRepository:
    def __init__(self) -> None:
        self._runs: dict[str, AgentRun] = {}
        self._tasks: dict[tuple[str, str, str], AgentTask] = {}
        self._commands: dict[str, TaskControlCommand] = {}
        self._lock = threading.RLock()

    def create_task_run(self, run: AgentRun, *, initial_only: bool = True) -> tuple[AgentRun, bool]:
        """Publish once; False admits an exact attempt/child under its existing task."""
        with self._lock:
            if not initial_only:
                current = self._runs.get(run.run_id)
                return (
                    (copy.deepcopy(current), False)
                    if current is not None
                    else (self._save(run), True)
                )
            key = self._task_key(tenant_id_of_run(run), run.user_id, self._run_task_id(run))
            task = self._tasks.get(key)
            if task is not None:
                current = self._runs.get(task.active_run_id)
                if current is None:
                    raise ValueError("任务账本缺少执行记录")
                return copy.deepcopy(current), False
            return self._save(run), True

    def save(self, run: AgentRun) -> AgentRun:
        return self._save(run)

    def save_retry_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        from app.application.agent_orchestrator.run_lifecycle import validate_safe_retry_update

        with self._lock:
            current = self._runs.get(previous.run_id)
            if current is None or current.to_dict() != previous.to_dict():
                return False
            validate_safe_retry_update(run, current)
            self._save(run, allow_safe_retry=True)
            return True

    def _save(
        self,
        run: AgentRun,
        *,
        allow_safe_retry: bool = False,
        allow_planning_replacement: bool = False,
        require_requested_status: bool = False,
        allow_plan_revision: bool = False,
    ) -> AgentRun:
        from app.application.agent_orchestrator.business_harness import (
            ensure_terminal_business_result,
        )
        from app.application.agent_orchestrator.run_sql_repository import preserve_run_evidence

        with self._lock:
            previous = self._runs.get(run.run_id)
            requested_status = run.status
            preserve_run_evidence(
                run,
                previous,
                allow_safe_retry=allow_safe_retry,
                allow_planning_replacement=allow_planning_replacement,
                allow_plan_revision=allow_plan_revision,
            )
            preserved_status = run.status
            ensure_terminal_business_result(run)
            if previous is not None and run.status != preserved_status:
                assert_legacy_transition("agent", previous.status, run.status)
            if require_requested_status and run.status != requested_status:
                raise LegacyTransitionError("权威回执未接受请求的任务状态")
            from app.application.agent_orchestrator.run_terminal_metrics import (
                record_state_transition,
                record_terminal_transition,
            )

            record_state_transition(run, previous, requested_status=requested_status)
            run.touch()
            self._runs[run.run_id] = copy.deepcopy(run)
            key = self._task_key(
                tenant_id_of_run(run),
                run.user_id,
                self._run_task_id(run),
            )
            self._tasks[key] = copy.deepcopy(task_from_run(run, existing=self._tasks.get(key)))
            record_terminal_transition(run, previous)
            return copy.deepcopy(run)

    def save_stream_interruption_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        from app.application.agent_orchestrator.run_sql_repository import (
            valid_stream_interruption_update,
        )

        if not valid_stream_interruption_update(run, previous):
            return False
        return self._save_if_unchanged(run, previous)

    def save_control_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        from app.application.agent_orchestrator.run_sql_repository import valid_control_update

        return valid_control_update(run, previous) and self._save_if_unchanged(run, previous)

    def save_stream_tool_audit_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        from app.application.agent_orchestrator.run_sql_repository import (
            valid_stream_tool_audit_update,
        )

        return valid_stream_tool_audit_update(run, previous) and self._save_if_unchanged(
            run, previous
        )

    def _save_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        with self._lock:
            current = self._runs.get(previous.run_id)
            if (
                run.run_id != previous.run_id
                or current is None
                or current.to_dict() != previous.to_dict()
            ):
                return False
            try:
                self._save(run, allow_planning_replacement=True, require_requested_status=True)
            except LegacyTransitionError:
                return False
            return True

    def save_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        return self._save_if_unchanged(run, previous)

    def commit_plan_revision(
        self,
        run: AgentRun,
        previous: AgentRun,
        *,
        parent: AgentRun | None = None,
        parent_previous: AgentRun | None = None,
    ) -> bool:
        from app.application.agent_orchestrator.plan_revision_storage import (
            validate_revision_parent,
            validate_revision_update,
        )

        validate_revision_parent(previous, parent, parent_previous, candidate=run)
        validate_revision_update(run, previous)
        with self._lock:
            pairs = [(run, previous)]
            if parent is not None and parent_previous is not None:
                pairs.insert(0, (parent, parent_previous))
            for candidate, original in pairs:
                current = self._runs.get(original.run_id)
                if current is None or current.to_dict() != original.to_dict():
                    return False
            identities = {original.run_id for _, original in pairs}
            if any(
                command.run_id in identities
                and command.status == "requested"
                and command.action in {"pause", "cancel"}
                for command in self._commands.values()
            ):
                return False
            original_runs, original_tasks = copy.deepcopy(self._runs), copy.deepcopy(self._tasks)
            try:
                validate_revision_parent(previous, parent, parent_previous, candidate=run)
                for candidate, original in pairs:
                    self._save(
                        candidate,
                        allow_planning_replacement=True,
                        allow_plan_revision=candidate.run_id == run.run_id,
                        require_requested_status=True,
                    )
            except (ValueError, TypeError):
                self._runs, self._tasks = original_runs, original_tasks
                raise
            return True

    def get(self, run_id: str) -> AgentRun | None:
        with self._lock:
            run = self._runs.get(str(run_id or ""))
            return copy.deepcopy(run) if run is not None else None

    def list_recent(
        self,
        *,
        user_id: str | None = None,
        limit: int = 50,
        tenant_id: str | None = None,
        mod_id: str | None = None,
        matches: Callable[[AgentRun], bool] | None = None,
        runtime_scope: RunContextScope | None = None,
        status: str | None = None,
    ) -> list[AgentRun]:
        with self._lock:
            runs = list(self._runs.values())
        if user_id is not None:
            runs = [run for run in runs if run.user_id == user_id]
        if status is not None:
            runs = [run for run in runs if run.status == status]
        if tenant_id is not None:
            runs = [run for run in runs if tenant_id_of_run(run) == tenant_id]
        if mod_id is not None:
            runs = [run for run in runs if mod_id_of_run(run) == mod_id]
        if runtime_scope is not None:
            runs = [run for run in runs if runtime_scope.matches(run)]
        if matches is not None:
            runs = [run for run in runs if matches(run)]
        runs.sort(key=lambda run: run.updated_at, reverse=True)
        return [copy.deepcopy(run) for run in runs[: max(0, int(limit))]]

    def list_task_runs(self, *, user_id: str, task_id: str) -> list[AgentRun]:
        wanted_user = str(user_id or "")
        wanted_task = str(task_id or "")
        with self._lock:
            runs = [
                copy.deepcopy(run)
                for run in self._runs.values()
                if run.user_id == wanted_user
                and isinstance(run.metadata.get("task_context"), dict)
                and str(run.metadata["task_context"].get("task_id") or "") == wanted_task
            ]
        runs.sort(key=lambda run: (run.created_at, run.run_id))
        return runs

    def list_task_runs_for_user(self, *, user_id: str) -> list[AgentRun]:
        wanted_user = str(user_id or "")
        with self._lock:
            return [copy.deepcopy(run) for run in self._runs.values() if run.user_id == wanted_user]

    def list_run_scopes(self, *, user_id: str) -> dict[str, list[tuple[str, str, str]]]:
        """One pass over the principal's runs for list filtering (no full run hydration)."""
        wanted_user = str(user_id or "")
        scopes: dict[str, list[tuple[str, str, str]]] = {}
        with self._lock:
            runs = [run for run in self._runs.values() if run.user_id == wanted_user]
        for run in runs:
            context = run.metadata.get("task_context")
            if not isinstance(context, dict):
                continue
            task_id = str(context.get("task_id") or "")
            if not task_id:
                continue
            scopes.setdefault(task_id, []).append(
                (run.user_id, tenant_id_of_run(run), mod_id_of_run(run))
            )
        return scopes

    def storage_identity(self) -> object:
        return self

    def recent_task_refs(
        self, *, user_id: str | None = None, tenant_id: str | None = None, limit: int = 200
    ) -> list[tuple[str, str, str]]:
        """(run_id, task_id, tenant_id) of recent runs without hydrating payloads."""
        with self._lock:
            runs = list(self._runs.values())
        if user_id is not None:
            runs = [run for run in runs if run.user_id == user_id]
        if tenant_id is not None:
            runs = [run for run in runs if tenant_id_of_run(run) == tenant_id]
        runs.sort(key=lambda run: run.updated_at, reverse=True)
        refs: list[tuple[str, str, str]] = []
        for run in runs[: max(0, int(limit))]:
            context = run.metadata.get("task_context")
            task_id = str(context.get("task_id") or "") if isinstance(context, dict) else ""
            if task_id:
                refs.append((run.run_id, task_id, tenant_id_of_run(run)))
        return refs

    def task_keys(self, *, user_id: str) -> set[tuple[str, str]]:
        with self._lock:
            return {
                (task.tenant_id, task.task_id)
                for task in self._tasks.values()
                if task.user_id == user_id
            }

    def save_task(self, task: AgentTask) -> AgentTask:
        with self._lock:
            key = self._task_key(task.tenant_id, task.user_id, task.task_id)
            current = self._tasks.get(key)
            if current is not None and (
                current.active_run_id,
                current.attempt,
                current.updated_at,
            ) != (task.active_run_id, task.attempt, task.updated_at):
                return copy.deepcopy(current)
            self._tasks[key] = copy.deepcopy(task)
        return copy.deepcopy(task)

    def get_task(
        self, *, user_id: str, task_id: str, tenant_id: str | None = None
    ) -> AgentTask | None:
        with self._lock:
            if tenant_id is not None:
                task = self._tasks.get(self._task_key(tenant_id, user_id, task_id))
                return copy.deepcopy(task) if task is not None else None
            matches = [
                task
                for (_, owner, candidate_task_id), task in self._tasks.items()
                if owner == str(user_id or "") and candidate_task_id == str(task_id or "")
            ]
            if len(matches) != 1:
                return None
            return copy.deepcopy(matches[0])

    def list_tasks(
        self,
        *,
        user_id: str,
        tenant_id: str | None = None,
        limit: int = 50,
        include_archived: bool = False,
        offset: int = 0,
    ) -> list[AgentTask]:
        with self._lock:
            tasks = [task for (_, owner, _), task in self._tasks.items() if owner == str(user_id)]
        if tenant_id is not None:
            tasks = [task for task in tasks if task.tenant_id == tenant_id]
        if not include_archived:
            tasks = [task for task in tasks if not task.archived_at]
        tasks.sort(key=lambda task: (task.updated_at, task.task_id), reverse=True)
        return [
            copy.deepcopy(task)
            for task in tasks[max(0, int(offset)) : max(0, int(offset)) + max(0, int(limit))]
        ]

    def archive_task(
        self,
        *,
        user_id: str,
        task_id: str,
        archived_at: str,
        tenant_id: str | None = None,
    ) -> AgentTask | None:
        with self._lock:
            task = self.get_task(user_id=user_id, task_id=task_id, tenant_id=tenant_id)
            if task is None:
                return None
            task.archived_at = archived_at
            task.touch()
            key = self._task_key(task.tenant_id, task.user_id, task.task_id)
            self._tasks[key] = copy.deepcopy(task)
            return copy.deepcopy(task)

    def request_task_control(
        self, run_id: str, action: str, *, requested_by: str = ""
    ) -> TaskControlCommand:
        with self._lock:
            run = self._runs.get(str(run_id or ""))
            task_id = self._run_task_id(run) if run is not None else ""
            now = utc_now_iso()
            for previous in self._commands.values():
                if previous.run_id == str(run_id or "") and previous.status == "requested":
                    previous.status = "superseded"
                    previous.applied_at = now
            command = TaskControlCommand(
                task_id=task_id,
                run_id=str(run_id or ""),
                action=cast(TaskControlAction, str(action)),
                requested_by=requested_by,
            )
            self._commands[command.command_id] = copy.deepcopy(command)
            return copy.deepcopy(command)

    def latest_task_control(self, run_id: str) -> TaskControlCommand | None:
        with self._lock:
            commands = [
                command
                for command in self._commands.values()
                if command.run_id == str(run_id or "")
            ]
        if not commands:
            return None
        commands.sort(key=lambda command: (command.created_at, command.command_id), reverse=True)
        return copy.deepcopy(commands[0])

    def mark_task_control(
        self, command_id: str, status: str, *, applied_at: str = ""
    ) -> TaskControlCommand | None:
        with self._lock:
            command = self._commands.get(str(command_id or ""))
            if command is None:
                return None
            command.status = cast(TaskControlStatus, str(status))
            command.applied_at = applied_at
            self._commands[command.command_id] = copy.deepcopy(command)
            return copy.deepcopy(command)

    def list_events(self, run_id: str, *, after_event_id: str | None = None) -> list[RunEvent]:
        run = self.get(run_id)
        if run is None:
            return []
        events = run.events
        if after_event_id:
            for idx, event in enumerate(events):
                if event.event_id == after_event_id:
                    events = events[idx + 1 :]
                    break
        return [copy.deepcopy(event) for event in events]

    def clear(self) -> None:
        with self._lock:
            self._runs.clear()
            self._tasks.clear()
            self._commands.clear()

    @staticmethod
    def _task_key(tenant_id: str, user_id: str, task_id: str) -> tuple[str, str, str]:
        return str(tenant_id or ""), str(user_id or ""), str(task_id or "")

    @staticmethod
    def _run_task_id(run: AgentRun | None) -> str:
        if run is None:
            return ""
        context = run.metadata.get("task_context")
        if isinstance(context, dict):
            return str(context.get("task_id") or run.run_id)
        return run.run_id


_agent_run_repository: AgentRunRepository | None = None
_agent_run_repository_status: dict[str, str | bool] = {
    "mode": "uninitialized",
    "durable": False,
    "degraded_reason": "",
}


def agent_memory_mode_enabled() -> bool:
    """Memory storage requires an explicit development mode for both run and queue."""
    return os.environ.get("FHD_ENV", "").strip().lower() in {
        "development",
        "dev",
        "test",
    } and os.environ.get("XCAGI_AGENT_RUN_REQUIRE_DURABLE", "").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }


def get_agent_run_repository() -> AgentRunRepository:
    global _agent_run_repository, _agent_run_repository_status
    if _agent_run_repository is None:
        if agent_memory_mode_enabled():
            _agent_run_repository = InMemoryAgentRunRepository()
            _agent_run_repository_status = {
                "mode": "memory",
                "durable": False,
                "degraded_reason": "explicit development mode",
            }
        else:
            try:
                repository = SQLAlchemyAgentRunRepository()
                repository.list_recent(limit=1)
            except RECOVERABLE_ERRORS as exc:
                raise RuntimeError("durable AgentRun repository unavailable") from exc
            _agent_run_repository = repository
            _agent_run_repository_status = {
                "mode": "sqlalchemy",
                "durable": True,
                "degraded_reason": "",
            }
    return _agent_run_repository


def get_agent_run_repository_status() -> dict[str, str | bool]:
    get_agent_run_repository()
    return dict(_agent_run_repository_status)


def set_agent_run_repository_for_tests(repository: AgentRunRepository | None) -> None:
    global _agent_run_repository, _agent_run_repository_status
    _agent_run_repository = repository
    _agent_run_repository_status = {
        "mode": "memory" if isinstance(repository, InMemoryAgentRunRepository) else "uninitialized",
        "durable": False,
        "degraded_reason": "",
    }
