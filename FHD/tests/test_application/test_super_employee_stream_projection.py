"""External progress is read from the original approved SQL run, never re-executed."""

from __future__ import annotations

import asyncio
import copy
import json
import time

import pytest

from app.application.super_employee import canonical
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_super_employee_canonical import approve
from tests.test_application.test_super_employee_canonical import core as core


@pytest.fixture(autouse=True)
def isolated_call_ledger(monkeypatch, tmp_path):
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "tool-idempotency.sqlite"))


def submit_stream(core):
    async def collect():
        return [
            row
            async for row in core.service.invoke_stream(
                user_id=core.actor.user_id, message="task", context=core.context
            )
        ]

    return asyncio.run(collect())


def native_output(core, attempts, *, inspect_saved=False):
    async def stream(**kwargs):
        attempts.append(copy.deepcopy(kwargs))
        run_id = kwargs["context"]["agent_run_id"]
        yield {"type": "status", "text": "正在执行"}
        yield {"type": "token", "text": "original "}
        await asyncio.sleep(canonical._STREAM_FLUSH_SECONDS + 0.02)
        if inspect_saved:
            saved = core.repo.get(run_id)
            assert saved.status == "running"
            assert saved.events[-1].event_type == "tool.external.token"
            assert saved.events[-1].data["text"] == "original "
        yield {"type": "token", "text": "output"}
        yield {
            "type": "done",
            "result": {"response": "original output", "dispatcher": "cli_stream"},
        }

    return stream


def test_approved_stream_persists_progress_before_completion_and_replay_is_read_only(
    core, monkeypatch
):
    from app.fastapi_routes.domains.agent.event_routes import list_agent_run_events
    from app.infrastructure.auth.agent_principal import require_agent_principal

    attempts = []
    monkeypatch.setattr(
        core.service, "_invoke_native_stream", native_output(core, attempts, inspect_saved=True)
    )
    waiting = submit_stream(core)[-1]["result"]
    assert waiting["execution_state"] == "waiting_approval" and attempts == []
    assert not any(
        row.event_type.startswith("tool.external.")
        for row in core.repo.get(waiting["run_id"]).events
    )

    completed = approve(core, waiting)
    assert completed.status == "completed", completed.error
    events = [
        row
        for row in core.repo.get(completed.run_id).events
        if row.event_type.startswith("tool.external.")
    ]
    assert [row.data["text"] for row in events] == ["正在执行", "original ", "output"]
    assert [row.data["sequence"] for row in events] == [1, 2, 3]
    assert all(row.data["call_id"] == completed.tool_calls[0].call_id for row in events)
    principal = require_agent_principal(core.actor.request, x_user_id=None)
    response = list_agent_run_events(
        completed.run_id, after_event_id=events[0].event_id, principal=principal
    )
    assert [
        row["data"]["text"]
        for row in response["data"]
        if row["event_type"].startswith("tool.external.")
    ] == ["original ", "output"]
    replay = submit_stream(core)[-1]["result"]
    assert replay["run_id"] == completed.run_id and replay["success"] is True
    assert len(attempts) == 1
    assert replay["stream_events_complete"] is True


def test_existing_sse_cursor_revalidates_live_session_before_each_original_event(core, monkeypatch):
    from app.db.models.user import Session as UserSession
    from app.fastapi_routes.domains.agent.event_routes import stream_agent_run_events
    from app.infrastructure.auth.agent_principal import require_agent_principal
    from app.infrastructure.auth.agent_stream import require_stream_authorizer

    attempts = []
    monkeypatch.setattr(core.service, "_invoke_native_stream", native_output(core, attempts))
    completed = approve(core, submit_stream(core)[-1]["result"])
    status = next(event for event in completed.events if event.event_type == "tool.external.status")
    principal = require_agent_principal(core.actor.request, x_user_id=None)

    async def observe():
        response = await stream_agent_run_events(
            completed.run_id,
            after_event_id=status.event_id,
            principal=principal,
            authorize=require_stream_authorizer(core.actor.request, principal),
        )
        first = await anext(response.body_iterator)
        assert '"text": "original "' in first
        with core.actor.factory.begin() as db:
            db.delete(db.get(UserSession, core.actor.session_row_id))
        rest = [chunk async for chunk in response.body_iterator]
        assert rest == ["event: stream.closed\ndata: {}\n\n"]

    asyncio.run(observe())
    assert len(attempts) == 1


@pytest.mark.parametrize("transport", ["stream", "json"])
def test_mobile_admission_and_public_snapshot_share_the_original_stream_receipt(
    core, monkeypatch, tmp_path, transport
):
    from app.fastapi_routes.domains.agent.agent_routes import get_agent_run
    from app.fastapi_routes.mobile_extensions.models import CodexSuperEmployeeMobileMessageBody
    from app.fastapi_routes.mobile_extensions.routes_super_employee import (
        SuperEmployeeRoutes,
        SuperEmployeeRoutesPorts,
    )
    from app.infrastructure.auth.agent_principal import require_agent_principal

    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "dialogue"))
    attempts = []
    monkeypatch.setattr(core.service, "_invoke_native_stream", native_output(core, attempts))
    monkeypatch.setattr(
        core.service,
        "_compose_direct_chat_reply",
        lambda text, context: (attempts.append(context) or "original output", "codex_cli"),
    )
    component = SuperEmployeeRoutes(
        SuperEmployeeRoutesPorts(
            mobile_request_user_id=lambda request, user: core.actor.user_id,
            require_mobile_admin=lambda request, user: ({}, None),
            codex_super_employee_service=lambda: core.service,
            claude_super_employee_service=lambda: core.service,
            cursor_super_employee_service=lambda: core.service,
            trae_super_employee_service=lambda: core.service,
            mobile_session_meta=lambda request: {},
            factory_context=lambda **kwargs: kwargs["base"],
            stream_super_employee_invoke=lambda *args: component._stream_super_employee_invoke(
                *args
            ),
            sse_line=lambda payload: ("data: " + json.dumps(payload) + "\n\n").encode(),
        ),
        lambda: None,
    )

    async def admit():
        body = {
            "message": "task",
            "context": {
                **core.context,
                "conversation_id": "original-conversation",
                "turn_id": "original-turn",
                "idempotency_key": "original-turn",
            },
        }
        if transport == "json":
            response = await component._invoke(
                core.actor.request, "codex", CodexSuperEmployeeMobileMessageBody(**body), None
            )
            return [{"type": "done", "result": response["data"]}]
        response = await component._stream_super_employee_invoke(
            core.actor.request, "codex", body, None
        )
        chunks = b"".join([chunk async for chunk in response.body_iterator]).decode()
        return [json.loads(line[6:]) for line in chunks.splitlines() if line.startswith("data: ")]

    events = asyncio.run(admit())
    waiting = events[-1]["result"]
    assert waiting["execution_state"] == "waiting_approval", waiting
    assert attempts == []
    if transport == "stream":
        assert events[0]["run_id"] == waiting["run_id"]
    completed = approve(core, waiting)
    assert completed.status == "completed", completed.error
    principal = require_agent_principal(core.actor.request, x_user_id=None)
    snapshot = get_agent_run(completed.run_id, principal=principal)["data"]
    assert snapshot["status"] == snapshot["steps"][0]["status"] == "completed", (
        snapshot.get("error"),
        snapshot["steps"][0].get("error"),
        snapshot["steps"][0].get("output"),
    )
    assert snapshot["metadata"]["runtime_context"]["turn_id"] == "original-turn"
    assert snapshot["metadata"]["runtime_context"]["conversation_id"] == "original-conversation"
    assert type(snapshot["metadata"]["runtime_context"]["_conversation_revision"]) is int
    receipt = snapshot["steps"][0]["output"]["external_receipt"]
    assert receipt["dispatch"]["request_id"] == snapshot["steps"][0]["params"]["request_id"]
    assert receipt["dispatch"]["status"] == "completed"
    assert receipt["assistant_message"]["body"] == "original output"
    assert len(attempts) == len(core.repo.list_recent()) == 1


@pytest.mark.parametrize("changed", ["owner", "run", "step", "call", "request", "tool", "text"])
def test_stream_observation_cannot_change_original_identity_or_rewrite_text(
    core, monkeypatch, changed
):
    attempts = []
    monkeypatch.setattr(core.service, "_invoke_native_stream", native_output(core, attempts))
    completed = approve(core, submit_stream(core)[-1]["result"])
    assert completed.status == "completed", (
        completed.error,
        completed.tool_calls[0].metadata.get("verification"),
    )
    context = attempts[0]["context"]
    before = core.repo.get(completed.run_id).to_dict()
    user_id, tool = core.actor.user_id, "codex"
    event = {"type": "token", "text": "original "}
    if changed == "owner":
        user_id += 1
    elif changed == "tool":
        tool = "claude"
    elif changed == "text":
        event["text"] = "rewritten"
    else:
        context["request_id" if changed == "request" else f"agent_{changed}_id"] = "foreign"
    assert canonical._record_stream_events(user_id, tool, context, [event], 2) is False
    assert core.repo.get(completed.run_id).to_dict() == before
    assert len(attempts) == 1


@pytest.mark.parametrize("pattern", ["fragments", "large_token", "many_statuses"])
def test_stream_progress_has_bounded_size_and_write_rate_without_changing_result(
    core, monkeypatch, pattern
):
    attempts, writes = [], []
    save = core.repo.save_if_unchanged
    body = "x" * (canonical._STREAM_MAX_CHARS + 1) if pattern == "large_token" else "output"

    async def stream(**kwargs):
        attempts.append(kwargs)
        if pattern == "large_token":
            yield {"type": "token", "text": body}
        else:
            kind = "token" if pattern == "fragments" else "status"
            for _ in range(2000 if pattern == "fragments" else 140):
                yield {"type": kind, "text": "x"}
        yield {"type": "done", "result": {"response": body, "dispatcher": "cli_stream"}}

    def record_progress(candidate, previous, **kwargs):
        if candidate.events[-1].event_type.startswith("tool.external."):
            writes.append(time.monotonic())
        return save(candidate, previous, **kwargs)

    monkeypatch.setattr(core.service, "_invoke_native_stream", stream)
    monkeypatch.setattr(core.repo, "save_if_unchanged", record_progress)
    completed = approve(core, submit_stream(core)[-1]["result"])
    assert completed.status == "completed", completed.error
    progress = [
        event for event in completed.events if event.event_type.startswith("tool.external.")
    ]
    assert len(progress) <= canonical._STREAM_MAX_EVENTS
    assert max(len(event.data["text"]) for event in progress) <= canonical._STREAM_EVENT_CHARS
    assert sum(len(event.data["text"]) for event in progress) <= canonical._STREAM_MAX_CHARS
    assert len(writes) <= (2 if pattern == "fragments" else 9)
    assert all(
        right - left >= canonical._STREAM_FLUSH_SECONDS for left, right in zip(writes, writes[1:])
    )
    receipt = completed.steps[0].output["external_receipt"]
    assert receipt["assistant_message"]["body"] == body
    assert receipt["stream_events_complete"] is (pattern == "fragments")
    assert len(attempts) == 1


def test_observation_storage_failure_preserves_one_known_terminal_receipt(core, monkeypatch):
    attempts = []
    monkeypatch.setattr(core.service, "_invoke_native_stream", native_output(core, attempts))
    save = core.repo.save_if_unchanged

    def reject_progress(candidate, previous, **kwargs):
        if candidate.events[-1].event_type.startswith("tool.external."):
            return False
        return save(candidate, previous, **kwargs)

    monkeypatch.setattr(core.repo, "save_if_unchanged", reject_progress)
    completed = approve(core, submit_stream(core)[-1]["result"])
    assert completed.status == "completed", completed.error
    replay = submit_stream(core)[-1]["result"]
    assert replay["success"] is True and replay["stream_events_complete"] is False
    assert len(attempts) == 1
