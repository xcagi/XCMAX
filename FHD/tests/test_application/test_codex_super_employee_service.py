from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.application.codex_super_employee_service import (
    CODEX_DIRECT_MESSAGE_KIND,
    CodexSuperEmployeeService,
)
from app.domain.task_lifecycle.results import (
    execution_result_error,
    execution_result_outcome_unknown,
)
from tests.test_application.test_super_employee_dispatch_recovery import _ack


def fake_codex_runner(reply: str, seen: list[list[str]] | None = None):
    def runner(cmd, **kwargs):
        seen.append(list(cmd)) if seen is not None else None
        output_path = Path(cmd[cmd.index("--output-last-message") + 1])
        output_path.write_text(reply, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout=reply, stderr="")

    return runner


def test_codex_super_employee_invoke_writes_outbox_when_dispatch_not_configured(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
    monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "0")
    monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", raising=False)
    monkeypatch.delenv("MODSTORE_PARA_DELEGATE_WEBHOOK", raising=False)

    svc = CodexSuperEmployeeService(storage_root=tmp_path)
    # Isolate the local CLI: when dispatch is not accepted, invoke() falls back to a
    # local Codex CLI reply if one is installed, which rewrites status queued->completed.
    # That CLI-present fallback's status=completed semantics for an un-dispatched task is
    # the historical #35 bug (see ARCHIVE_POINTER.md); we deliberately disable the CLI
    # here so this test verifies the intended "dispatch not configured -> outbox -> queued"
    # contract deterministically on any machine (CI without a CLI, or a dev box with one).
    monkeypatch.setattr(svc, "_cli_reply_body", lambda text, context: "")
    result = svc._invoke_native(user_id=1, message="修复登录问题", context={"source": "test"})

    dispatch = result["dispatch"]
    assert dispatch["status"] == "queued"
    assert dispatch["queued"] is True
    assert dispatch["device_scope"] == "all_devices"
    assert Path(dispatch["outbox_path"]).is_file()
    assert result["employee"]["id"] == "codex-super-employee"
    assert [m["role"] for m in result["messages"]] == ["user", "system"]
    assert result["assistant_message"]["body"] == "思考中..."
    assert result["assistant_message"]["kind"] == "dispatcher"


def test_codex_super_employee_list_messages_is_user_scoped(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
    monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "0")
    monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", raising=False)
    svc = CodexSuperEmployeeService(storage_root=tmp_path)
    svc._invoke_native(user_id=1, message="任务 A")
    svc._invoke_native(user_id=2, message="任务 B")

    user_one_messages = svc.list_messages(user_id=1)

    assert len(user_one_messages) == 2
    assert user_one_messages[0]["body"] == "任务 A"


def test_codex_super_employee_answers_identity_without_dispatch(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
    codex_bin = tmp_path / "codex"
    codex_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    codex_bin.chmod(0o755)
    monkeypatch.setenv("XCMAX_CODEX_CLI_PATH", str(codex_bin))
    monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_WEBHOOK", raising=False)
    seen: list[list[str]] = []

    svc = CodexSuperEmployeeService(
        storage_root=tmp_path,
        codex_cli_runner=fake_codex_runner("我是 Codex，一个真实接入的编程助手。", seen),
    )
    result = svc._invoke_native(user_id=1, message="你是谁")

    assert result["dispatch"]["status"] == "completed"
    assert result["dispatch"]["dispatcher"] == "codex_direct"
    assert result["assistant_message"]["role"] == "assistant"
    assert result["assistant_message"]["kind"] == CODEX_DIRECT_MESSAGE_KIND
    assert (
        "Codex" in result["assistant_message"]["body"]
        or "真实接入" in result["assistant_message"]["body"]
    )
    assert [m["role"] for m in result["messages"]] == ["user", "assistant"]
    request_id = result["dispatch"]["request_id"]
    stored = svc._messages.read_dispatch_request(1, request_id)
    assert stored["dispatch_receipt"]["status"] == "completed"
    assert stored["dispatch_receipt"]["dispatcher"] == "codex_direct"
    assert stored["dispatch_receipt"]["queued"] is False
    assert stored["dispatch_receipt"]["safe_to_fallback"] is False
    # 身份问答走本地直答，不进入 CLI。
    assert seen == []


def test_codex_super_employee_natural_question_uses_codex_cli_without_dispatch(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
    codex_bin = tmp_path / "codex"
    codex_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    codex_bin.chmod(0o755)
    monkeypatch.setenv("XCMAX_CODEX_CLI_PATH", str(codex_bin))
    seen: list[list[str]] = []
    svc = CodexSuperEmployeeService(
        storage_root=tmp_path,
        codex_cli_runner=fake_codex_runner("我不能查看你的真实账户额度。", seen),
    )

    result = svc._invoke_native(user_id=1, message="你有多少额度的")

    assert result["dispatch"]["dispatcher"] == "codex_cli"
    assert "不能查看你的真实账户额度" in result["assistant_message"]["body"]
    request_id = result["dispatch"]["request_id"]
    stored = svc._messages.read_dispatch_request(1, request_id)
    assert stored["dispatch_receipt"]["status"] == "completed"
    assert stored["dispatch_receipt"]["dispatcher"] == "codex_cli"
    assert stored["dispatch_receipt"]["queued"] is False
    assert stored["dispatch_receipt"]["safe_to_fallback"] is False
    assert any("你有多少额度的" in part for part in seen[0])
    replay = svc._invoke_native(
        user_id=1, message="你有多少额度的", context={"request_id": request_id}
    )
    assert replay["dispatch"]["request_id"] == request_id
    assert replay["assistant_message"]["body"] == result["assistant_message"]["body"]
    assert len(seen) == 1
    assert len(list((tmp_path / "codex_super_employee" / "outbox").glob("*.json"))) == 1


def test_codex_super_employee_backfills_stuck_identity_dispatch(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
    messages_dir = tmp_path / "codex_super_employee"
    messages_dir.mkdir(parents=True)
    request_id = "req-identity"
    rows = [
        {
            "id": "user-1",
            "user_id": 1,
            "role": "user",
            "body": "你是谁",
            "created_at": "2026-06-19T00:00:00Z",
            "dispatch_request_id": request_id,
            "status": "sent",
        },
        {
            "id": "dispatcher-1",
            "user_id": 1,
            "role": "system",
            "body": "Para 任务运行中：0/1 个子任务完成，进度 40%。任务 ID：task-identity",
            "created_at": "2026-06-19T00:00:01Z",
            "dispatch_request_id": request_id,
            "status": "running",
            "kind": "dispatcher",
            "task_id": "task-identity",
        },
    ]
    (messages_dir / "messages.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    svc = CodexSuperEmployeeService(storage_root=tmp_path)

    first = svc.list_messages(user_id=1)
    second = svc.list_messages(user_id=1)

    direct = [item for item in first if item["kind"] == CODEX_DIRECT_MESSAGE_KIND]
    assert len(direct) == 1
    assert direct[0]["dispatch_request_id"] == request_id
    assert "我是超级员工-Codex" in direct[0]["body"]
    assert sum(1 for item in second if item["kind"] == CODEX_DIRECT_MESSAGE_KIND) == 1


def test_codex_super_employee_history_never_reexecutes_a_stuck_natural_question(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "disabled")
    codex_bin = tmp_path / "codex"
    codex_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    codex_bin.chmod(0o755)
    monkeypatch.setenv("XCMAX_CODEX_CLI_PATH", str(codex_bin))
    messages_dir = tmp_path / "codex_super_employee"
    messages_dir.mkdir(parents=True)
    request_id = "req-quota"
    rows = [
        {
            "id": "user-quota",
            "user_id": 1,
            "role": "user",
            "body": "你有多少额度的",
            "created_at": "2026-06-19T00:00:00Z",
            "dispatch_request_id": request_id,
            "status": "sent",
        },
        {
            "id": "dispatcher-quota",
            "user_id": 1,
            "role": "system",
            "body": "已进入软件内 Codex 任务队列，等待全设备 Codex 接走。",
            "created_at": "2026-06-19T00:00:01Z",
            "dispatch_request_id": request_id,
            "status": "queued",
            "kind": "dispatcher",
        },
    ]
    (messages_dir / "messages.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    seen: list[list[str]] = []
    svc = CodexSuperEmployeeService(
        storage_root=tmp_path,
        codex_cli_runner=fake_codex_runner("我不能查看你的真实账户额度。", seen),
    )

    first = svc.list_messages(user_id=1)
    second = svc.list_messages(user_id=1)

    direct = [item for item in first if item["kind"] == CODEX_DIRECT_MESSAGE_KIND]
    assert direct == []
    assert not any(item["kind"] == CODEX_DIRECT_MESSAGE_KIND for item in second)
    assert seen == []
    assert any(item["dispatch_request_id"] == request_id for item in second)


def test_codex_super_employee_upgrades_legacy_dispatch_ack_and_syncs_status(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")

    messages_dir = tmp_path / "codex_super_employee"
    messages_dir.mkdir(parents=True)
    (messages_dir / "messages.jsonl").write_text(
        json.dumps(
            {
                "id": "legacy-1",
                "user_id": 1,
                "role": "assistant",
                "body": "已接入排比 Para/Codex 多设备调度器，任务已派发到 1 台设备。任务 ID：task-legacy-1",
                "created_at": "2026-06-19T00:00:00Z",
                "dispatch_request_id": "req-legacy",
                "status": "accepted",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/auth/guest":
            return httpx.Response(200, json={"token": "token-1"})
        if request.method == "GET" and request.url.path == "/api/tasks/task-legacy-1":
            return httpx.Response(
                200,
                json={
                    "task": {
                        "id": "task-legacy-1",
                        "status": "running",
                        "subTasks": [
                            {
                                "id": "sub-legacy-1",
                                "status": "running",
                                "progress": 40,
                                "logs": [{"content": "[e2e-agent] 调用 Codex CLI 修改代码"}],
                            }
                        ],
                    }
                },
            )
        return httpx.Response(404, json={"error": request.url.path})

    svc = CodexSuperEmployeeService(
        storage_root=tmp_path,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )

    messages = svc.list_messages(user_id=1)

    assert messages[0]["role"] == "system"
    assert messages[0]["kind"] == "dispatcher"
    assert messages[0]["task_id"] == "task-legacy-1"
    assert messages[0]["status"] == "running"
    assert "Para 任务运行中" in messages[0]["body"]


def test_codex_super_employee_marks_mobile_im_source_in_dispatch_request(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", "outbox")
    monkeypatch.setenv("XCMAX_CODEX_CLI_CHAT_ENABLED", "0")
    svc = CodexSuperEmployeeService(storage_root=tmp_path)

    result = svc._invoke_native(user_id=1, message="手机派工", context={"source": "mobile_im"})
    outbox_path = Path(result["dispatch"]["outbox_path"])
    payload = json.loads(outbox_path.read_text(encoding="utf-8"))

    assert payload["source"] == "xcagi_mobile_im"
    assert payload["raw_context"]["source"] == "mobile_im"


def test_codex_super_employee_dispatches_to_para_codex_device(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_DISPATCH_MODE", raising=False)
    monkeypatch.setenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_API_URL", "http://para.test")
    monkeypatch.delenv("XCMAX_CODEX_SUPER_EMPLOYEE_PARA_TOKEN", raising=False)
    monkeypatch.delenv("DEVFLEET_TOKEN", raising=False)

    seen: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8") or "{}") if request.content else {}
        seen.append((request.method, request.url.path, payload))
        if request.method == "GET" and request.url.path == "/api/health":
            return httpx.Response(200, json={"success": True, "task_request_recovery_version": 1})
        if request.method == "POST" and request.url.path == "/api/auth/guest":
            return httpx.Response(200, json={"token": "token-1"})
        if request.method == "GET" and request.url.path == "/api/devices":
            return httpx.Response(
                200,
                json={
                    "devices": [
                        {
                            "id": "device-1",
                            "name": "Mac 主设备 MODstore Bridge",
                            "status": "online",
                            "devTool": "trae",
                            "isPrimary": True,
                            "tools": [
                                {"toolName": "codex", "status": "idle", "currentTask": None},
                            ],
                        }
                    ]
                },
            )
        if request.method == "PUT" and request.url.path == "/api/devices/device-1/dev-tool":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "device": {
                        "id": "device-1",
                        "name": "Mac 主设备 MODstore Bridge",
                        "status": "online",
                        "devTool": "codex",
                        "isPrimary": True,
                        "tools": [{"toolName": "codex", "status": "idle"}],
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/api/tasks":
            assert payload["device_id"] == "device-1"
            assert payload["branch"] == "main"
            assert "提交到调度器分配的工作分支" in str(payload["prompt"])
            return _ack(request, task_id="task-1")
        if request.method == "GET" and request.url.path == "/api/tasks/task-1":
            return httpx.Response(
                200,
                json={
                    "task": {
                        "id": "task-1",
                        "status": "completed",
                        "subTasks": [
                            {
                                "id": "sub-1",
                                "status": "completed",
                                "tool_name": "codex",
                                "progress": 100,
                                "title": "修复管理端登录问题",
                                "device_name": "Mac 主设备 MODstore Bridge",
                                "completed_at": "2026-06-19T00:00:02Z",
                                "logs": [
                                    {"content": "子任务「修复管理端登录问题」已派发至 Mac"},
                                    {"content": "Codex 已完成修复并通过验证。"},
                                ],
                            }
                        ],
                    }
                },
            )
        return httpx.Response(404, json={"error": request.url.path})

    transport = httpx.MockTransport(handler)
    svc = CodexSuperEmployeeService(
        storage_root=tmp_path,
        http_client_factory=lambda: httpx.Client(transport=transport),
    )

    result = svc._invoke_native(user_id=1, message="修复管理端登录问题", context={"source": "test"})

    dispatch = result["dispatch"]
    assert dispatch["status"] == "accepted"
    assert dispatch["dispatcher"] == "para_api"
    assert dispatch["task_id"] == "task-1"
    assert dispatch["devices"][0]["device_id"] == "device-1"
    assert result["assistant_message"]["body"] == "思考中..."
    assert result["assistant_message"]["role"] == "system"
    assert any(
        item["role"] == "assistant" and "Codex 已完成修复并通过验证" in item["body"]
        for item in result["messages"]
    )
    assert ("PUT", "/api/devices/device-1/dev-tool", {"devTool": "codex"}) in seen


@pytest.mark.parametrize(
    ("scenario", "code", "exit_code", "partial", "started"),
    [
        ("stdout", "cli_nonzero_exit", 23, "partial stdout", True),
        ("file", "cli_nonzero_exit", 23, "partial file", True),
        ("empty_failure", "cli_nonzero_exit", 23, "", True),
        ("empty_success", "cli_empty_response", 0, "", True),
        ("unknown_exit", "cli_execution_failed", None, "partial stdout", True),
        ("timeout", "cli_timeout", None, "partial stdout", True),
        ("launch", "cli_launch_failed", None, "", False),
    ],
)
def test_codex_public_invoke_preserves_cli_failure_evidence(
    tmp_path, monkeypatch, scenario, code, exit_code, partial, started
):
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        if scenario == "file":
            Path(cmd[cmd.index("--output-last-message") + 1]).write_text(partial)
        if scenario == "timeout":
            raise subprocess.TimeoutExpired(cmd, 1, output=partial.encode(), stderr=b"diagnostic")
        if scenario == "launch":
            raise FileNotFoundError("fixture CLI missing")
        return SimpleNamespace(
            returncode=exit_code,
            stdout=partial if scenario != "file" else "",
            stderr="diagnostic",
        )

    svc = CodexSuperEmployeeService(storage_root=tmp_path, codex_cli_runner=runner)
    monkeypatch.setattr(svc, "_cli_path", lambda: "fixture-codex")
    monkeypatch.setattr(svc, "_cli_workspace", lambda context: str(tmp_path))
    result = svc._invoke_native(user_id=7, message="描述当前任务", context={"mode": "chat"})

    assert result["success"] is False
    assert result["error_code"] == code
    assert result["exit_code"] == exit_code
    assert result["partial_text"] == partial
    assert result["execution_started"] is started
    assert result["outcome"] == ("unknown" if started else "failed")
    assert result["retryable"] is False
    assert result["dispatch"]["status"] == result["assistant_message"]["status"] == "failed"
    # Acceptance records whether execution began; it is not a completion receipt.
    assert result["dispatch"]["accepted"] is started
    assert execution_result_error(result) == result["dispatch"]["message"]
    assert execution_result_outcome_unknown(result) is started
    persisted = svc._messages.read_all_message_rows()[-1]
    assert persisted["cli_execution"]["termination_reason"] == result["termination_reason"]
    assert persisted["cli_execution"]["partial_text"] == partial
    assert partial in result["assistant_message"]["body"]
    svc.list_messages(user_id=7)
    assert len(calls) == 1


@pytest.mark.parametrize("termination", ["idle:1", "hardcap:1"])
def test_codex_public_timeout_takes_precedence_over_text_and_zero_exit(
    tmp_path, monkeypatch, termination
):
    svc = CodexSuperEmployeeService(storage_root=tmp_path)
    monkeypatch.setattr(svc, "_cli_path", lambda: "fixture-codex")
    monkeypatch.setattr(svc, "_cli_workspace", lambda context: str(tmp_path))
    monkeypatch.setattr(svc, "_run_cli_idle", lambda *args: (0, "partial result", "", termination))
    result = svc._invoke_native(user_id=1, message="描述当前任务", context={"mode": "chat"})
    assert result["error_code"] == "cli_timeout"
    assert result["termination_reason"] == termination
    assert result["partial_text"] == "partial result"
    assert result["assistant_message"]["status"] == "failed"


def test_failed_local_fallback_preserves_dispatch_acceptance_and_stops_replay(
    tmp_path, monkeypatch
):
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 9, "调用队列 partial local work", "fixture failure")

    svc = CodexSuperEmployeeService(storage_root=tmp_path, codex_cli_runner=runner)
    monkeypatch.setattr(svc, "_cli_path", lambda: "fixture-codex")
    monkeypatch.setattr(svc, "_cli_workspace", lambda context: str(tmp_path))
    monkeypatch.setattr(
        svc, "_dispatch", lambda request: {"accepted": False, "queued": True, "status": "queued"}
    )
    result = svc._invoke_native(user_id=1, message="修复登录问题", context={"mode": "code"})
    assert result["dispatch"]["accepted"] is False
    assert result["dispatch"]["execution_started"] is True
    stored = svc._messages.read_dispatch_request(1, result["dispatch"]["request_id"])
    assert stored["dispatch_receipt"]["accepted"] is False
    assert stored["dispatch_receipt"]["execution_started"] is True
    assert stored["dispatch_receipt"]["safe_to_fallback"] is False
    assert result["dispatch"]["status"] == "failed"
    assert result["dispatch"]["queued"] is False
    assert result["dispatch"]["fallback"] == "codex_cli"
    assert result["partial_text"] == "调用队列 partial local work"
    svc.list_messages(user_id=1)
    svc.list_messages(user_id=1)
    assert len(calls) == 1


def test_history_read_preserves_original_failure_without_cli_backfill(tmp_path, monkeypatch):
    from app.application.super_employee.cli import CliExecutionError

    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 7, "must not replace original evidence", "")

    svc = CodexSuperEmployeeService(storage_root=tmp_path, codex_cli_runner=runner)
    monkeypatch.setattr(svc, "_cli_path", lambda: "fixture-codex")
    monkeypatch.setattr(svc, "_cli_workspace", lambda context: str(tmp_path))
    request_id, task_id = "recorded-cli-request", "recorded-cli-task"
    failure = CliExecutionError(
        "Codex", "nonzero_exit", exit_code=7, partial_text="调用队列 partial backfill"
    )
    failure.receipt.update(request_id=request_id, task_id=task_id)
    rows = [
        svc._message_row(
            user_id=1,
            role="user",
            body="解释这段对话",
            created_at="fixture",
            request_id="pending-reply",
            status="sent",
        ),
        svc._message_row(
            user_id=1,
            role="user",
            body="原任务",
            created_at="fixture",
            request_id=request_id,
            status="sent",
        ),
        svc._message_row(
            user_id=1,
            role="assistant",
            body=failure.body,
            created_at="fixture",
            request_id=request_id,
            status="failed",
            extra={
                "kind": CODEX_DIRECT_MESSAGE_KIND,
                "task_id": task_id,
                "cli_execution": failure.receipt,
            },
        ),
    ]
    svc._append_messages(rows)
    first = svc.list_messages(user_id=1)
    second = svc.list_messages(user_id=1)
    assert first == second and len(first) == len(rows)
    assert first[-1]["status"] == "failed"
    assert first[-1]["dispatch_request_id"] == request_id and first[-1]["task_id"] == task_id
    assert "调用队列 partial backfill" in first[-1]["body"]
    assert svc._messages.read_all_message_rows() == rows
    assert calls == []


def test_history_read_preserves_pending_request_without_cli_backfill(tmp_path, monkeypatch):
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 7, "调用队列 partial backfill", "fixture failure")

    svc = CodexSuperEmployeeService(storage_root=tmp_path, codex_cli_runner=runner)
    monkeypatch.setattr(svc, "_cli_path", lambda: "fixture-codex")
    monkeypatch.setattr(svc, "_cli_workspace", lambda context: str(tmp_path))
    svc._append_messages(
        [
            svc._message_row(
                user_id=1,
                role="user",
                body="解释这段对话",
                created_at="fixture",
                request_id="pending-reply",
                status="sent",
            )
        ]
    )
    first = svc.list_messages(user_id=1)
    second = svc.list_messages(user_id=1)
    assert first == second
    assert len(first) == 1
    assert first[-1]["role"] == "user"
    assert first[-1]["status"] == "sent"
    assert first[-1]["body"] == "解释这段对话"
    assert "cli_execution" not in svc._messages.read_all_message_rows()[-1]
    assert calls == []
