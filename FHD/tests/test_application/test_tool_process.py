"""Exercise the shipped process adapter, including late subprocess side effects."""

import json
import multiprocessing
import os
import subprocess
import sys
import time

import psutil
import pytest

from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.tool_executor import (
    AgentToolExecutor,
    execute_with_tool_deadline,
)
from app.application.tool_execution_deadline import invocation_deadline


def _step(action="read", **params):
    return AgentStep(node_id=action, tool_id="fixture", action=action, params=params)


class FixtureExecutor(AgentToolExecutor):
    def execute(self, step, *, runtime_context):
        if step.action == "trace_context":
            from app.neuro_bus.tracer import get_trace_context

            return {"success": True, "pid": os.getpid(), **get_trace_context()}
        if step.action in {"route_receipt", "route_receipt_async"}:
            from app.infrastructure.llm.client import get_llm_client

            async def complete():
                get_llm_client().adapter.last_route_metadata = step.params["receipt"]

            if step.action == "route_receipt_async":
                import asyncio

                asyncio.run(complete())
            else:
                get_llm_client().adapter.last_route_metadata = step.params["receipt"]
            return {
                "success": True,
                **({"unserializable": object()} if step.params.get("invalid_result") else {}),
            }
        if step.action == "llm":
            from app.infrastructure.llm.client import get_llm_client, resolve_chat_model

            result = get_llm_client().chat.completions.create(
                model=resolve_chat_model(), messages=[]
            )
            return {"success": bool(result.choices), "model": result.model}
        if step.tool_id == "business_db":
            return {"success": True, "business_verification": {"verified": True, "record_id": 42}}
        if step.action == "typed_result":
            from datetime import date
            from decimal import Decimal

            return {"success": True, "price": Decimal("99.50"), "date": date(2026, 10, 21)}
        if step.action == "invalid_result":
            return {"success": True, "live_object": object()}
        if step.action == "raised_error":
            raise TypeError("password=do-not-export-this-secret")
        if step.action == "hang":
            script = (
                "import os,time,json;from pathlib import Path;"
                f"deadline=time.monotonic()+{step.params['late_after']};"
                f"Path({step.params['receipt']!r}).write_text(json.dumps([{os.getpid()},os.getpid(),deadline]));"
                "time.sleep(max(0,deadline-time.monotonic()));"
                f"Path({step.params['late']!r}).write_text('late')"
            )
            subprocess.Popen([sys.executable, "-c", script])
            while True:
                time.sleep(1)
        if step.action == "uncertain":
            with invocation_deadline(float("inf")) as budget:
                budget.uncertain.append({"kind": "http_timeout", "method": "POST"})
        return {"success": True, "tenant": runtime_context.get("tenant_id"), "pid": os.getpid()}


def test_non_catalog_worker_handoff_does_not_import_business_runtime():
    # A fresh interpreter catches cold imports hidden by the rest of this suite.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from types import SimpleNamespace
from app.application.agent_orchestrator.catalog_product_worker import (
    capture_catalog_worker_profile, restore_catalog_claim, restore_catalog_worker_profile,
)
assert capture_catalog_worker_profile(SimpleNamespace(tool_id="fixture")) is None
restore_catalog_worker_profile(None)
with restore_catalog_claim(None):
    pass
assert "app.mod_sdk.catalog_product_store" not in sys.modules
assert "app.application.agent_orchestrator.run_sql_repository" not in sys.modules
assert "app.db.models" not in sys.modules
""",
        ],
        check=True,
        timeout=5,
    )


def test_spawn_restores_the_attempt_trace_without_leaking_into_caller():
    from app.neuro_bus.tracer import get_trace_context

    before = get_trace_context()
    context = {
        "trace_id": "a" * 32,
        "span_id": "b" * 16,
        "request_id": "request-worker",
        "trace_flags": "00",
        "trace_state": "vendor=opaque",
    }
    result = execute_with_tool_deadline(
        FixtureExecutor(), _step("trace_context"), runtime_context=context, timeout_seconds=10
    )
    assert result["success"] is True
    assert result["pid"] != os.getpid()
    assert all(result[key] == value for key, value in context.items())
    assert get_trace_context() == before


@pytest.mark.parametrize("budget", [2, 8])
def test_real_adapter_reaps_hung_tool_and_child_then_reuses_executor(tmp_path, budget):
    executor = FixtureExecutor()
    children = {child.pid for child in multiprocessing.active_children()}
    late, receipt = tmp_path / "late", tmp_path / "receipt"
    start = time.monotonic()
    result = execute_with_tool_deadline(
        executor,
        _step("hang", late=str(late), receipt=str(receipt), late_after=budget + 3),
        runtime_context={"tenant_id": 7},
        timeout_seconds=budget,
    )
    print({"budget": budget, "result": result, "child_receipt": receipt.exists()})
    assert time.monotonic() - start < budget + 3
    if budget == 2 and not receipt.exists():
        code = result.get("reconciliation_evidence", result).get("error_code")
        assert result["retryable"] is False
        if code == "tool_worker_incomplete":
            # Ready/start can complete before the grandchild writes its receipt.
            assert result["outcome"] == "unknown" and result["reconciliation_required"]
        else:
            assert code == "tool_worker_not_started", result
        write_deadline = start + 2 * budget + 3
    else:
        assert result.get("outcome") == "unknown" and result["retryable"] is False, result
        worker_pid, child_pid, write_deadline = json.loads(receipt.read_text())
        assert all(not psutil.pid_exists(pid) for pid in (worker_pid, child_pid))
    assert {child.pid for child in multiprocessing.active_children()} <= children
    assert not late.exists()
    next_result = execute_with_tool_deadline(
        executor,
        _step(),
        runtime_context={"tenant_id": 9},
        timeout_seconds=5,
    )
    assert next_result["success"] and next_result["tenant"] == 9
    assert next_result["pid"] != os.getpid()
    time.sleep(max(0, write_deadline + 0.5 - time.monotonic()))
    assert not late.exists()


def test_child_unknown_io_cannot_be_hidden_by_successful_tool():
    result = execute_with_tool_deadline(
        FixtureExecutor(),
        _step("uncertain"),
        runtime_context={},
        timeout_seconds=5,
    )
    assert result["outcome"] == "unknown" and result["reconciliation_required"]
    assert result["io_reconciliation"] == [{"kind": "http_timeout", "method": "POST"}]


def test_spawned_write_target_returns_to_owner_and_conversation(monkeypatch):
    from app.application.agent_task_context import scoped_conversation_user_id
    from app.services import tools_workflow_common as targets

    monkeypatch.setattr(targets, "_RECENT_BUSINESS_DB_TARGETS", {})
    context = {
        "user_id": "2",
        "local_user_id": 2,
        "tenant_id": 7,
        "mod_id": "a",
        "session_id": "same",
    }
    step = AgentStep(
        node_id="write",
        tool_id="business_db",
        action="write",
        params={"entity": "customers", "operation": "create", "payload": {}},
    )
    assert execute_with_tool_deadline(
        FixtureExecutor(), step, runtime_context=context, timeout_seconds=5
    )["success"]
    key = scoped_conversation_user_id("2", context)
    assert targets.get_recent_business_db_target(key) == {"entity": "customers", "id": 42}
    for field, value in [
        ("local_user_id", 3),
        ("tenant_id", 8),
        ("mod_id", "b"),
        ("session_id", "other"),
    ]:
        assert (
            targets.get_recent_business_db_target(
                scoped_conversation_user_id("2", {**context, field: value})
            )
            is None
        )


@pytest.mark.parametrize("receipt", [None, {"verified": False, "record_id": 9}, {"verified": True}])
def test_follow_up_memory_never_queries_database_or_infers_an_unverified_record(
    monkeypatch, receipt
):
    from types import SimpleNamespace

    from app.services import tools_workflow_common as targets

    monkeypatch.setattr(targets, "_RECENT_BUSINESS_DB_TARGETS", {})
    monkeypatch.setattr(
        targets,
        "_business_db_target_candidates",
        lambda *_: pytest.fail("memory must not query DB"),
    )
    result = {"success": True, "data": {"id": 9}, "business_verification": receipt}
    executor = SimpleNamespace(execute_with_deadline=lambda *_, **__: result)
    step = AgentStep(
        node_id="write",
        tool_id="business_db",
        action="write",
        params={"entity": "customers", "operation": "create", "payload": {"id": 9}},
    )
    assert (
        execute_with_tool_deadline(
            executor, step, runtime_context={"user_id": "owner"}, timeout_seconds=5
        )
        is result
    )
    assert targets.get_recent_business_db_target("owner") is None


@pytest.mark.parametrize("client_kind", ["openai", "modstore"])
def test_spawned_non_agent_model_call_keeps_each_requests_model_and_credentials(
    monkeypatch, client_kind
):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from openai import OpenAI

    from app.infrastructure.llm.client import llm_client_scope

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.headers["Authorization"], payload["model"]))
            reply = {
                "id": "fixture",
                "object": "chat.completion",
                "created": 0,
                "model": payload["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "intent": payload["model"],
                                    "params_patch": {"keyword": "fixed"},
                                    "nodes": [
                                        {"node_id": "n", "tool_id": "clarify", "action": "ask"}
                                    ],
                                }
                            ),
                        },
                    }
                ],
            }
            is_stream = self.path == "/api/llm/chat/stream"
            if is_stream:
                reply["choices"][0]["delta"] = reply["choices"][0].pop("message")
            data = (
                f"data: {json.dumps(reply)}\n\ndata: [DONE]\n\n" if is_stream else json.dumps(reply)
            ).encode()
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/event-stream" if is_stream else "application/json"
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def execute(owner):
            from app.domain.shared_services.conversation.modstore_adapter import (
                ModstoreOpenAICompatibleClient,
                ModstorePlatformAdapter,
            )

            base = f"http://127.0.0.1:{server.server_port}"
            client = (
                OpenAI(api_key=f"fake-{owner}", base_url=f"{base}/v1")
                if client_kind == "openai"
                else ModstoreOpenAICompatibleClient(
                    ModstorePlatformAdapter(platform_url=base, auth_token=f"fake-{owner}")
                )
            )
            try:
                with llm_client_scope(client, owner):
                    result = execute_with_tool_deadline(
                        FixtureExecutor(),
                        _step("llm"),
                        runtime_context={"user_id": owner},
                        timeout_seconds=15,
                    )
            finally:
                if client_kind == "openai":
                    client.close()
            assert result == {
                "success": True,
                "model": owner,
            }

        try:
            with ThreadPoolExecutor(max_workers=2) as workers:
                list(workers.map(execute, ["owner-a", "owner-b"]))
        finally:
            server.shutdown()
            thread.join()
    assert sorted(seen) == [(f"Bearer fake-{owner}", owner) for owner in ["owner-a", "owner-b"]]


def test_default_adapter_refuses_unserializable_or_expired_start_without_dispatch():
    children = {child.pid for child in multiprocessing.active_children()}
    for context, budget, codes in (
        ({"transaction": object()}, 1, {"tool_context_not_serializable"}),
        ({}, 0.001, {"tool_worker_not_started", "tool_timeout_unknown"}),
    ):
        result = execute_with_tool_deadline(
            AgentToolExecutor(),
            _step(),
            runtime_context=context,
            timeout_seconds=budget,
        )
        assert result["error_code"] in codes and result["success"] is False, result
        assert {child.pid for child in multiprocessing.active_children()} <= children


def test_idempotency_payload_encodes_decimal_prices():
    from decimal import Decimal

    from app.application.agent_orchestrator.tool_process import dump_tool_output

    encoded = dump_tool_output({"price": Decimal("100.00"), "quantity": Decimal("2")})
    assert json.loads(encoded) == {"price": 100.0, "quantity": 2}


@pytest.mark.parametrize(
    ("failure_action", "failure_stage"),
    [("invalid_result", "result_encoding"), ("raised_error", "tool_execution")],
)
def test_real_adapter_transports_database_scalars_and_reports_unsupported_result(
    failure_action,
    failure_stage,
):
    executor = FixtureExecutor()
    result = execute_with_tool_deadline(
        executor,
        _step("typed_result"),
        runtime_context={},
        timeout_seconds=5,
    )
    assert result["success"] and result["price"] == 99.5
    assert result["date"] == "2026-10-21"
    started = time.monotonic()
    invalid = execute_with_tool_deadline(
        executor,
        _step(failure_action),
        runtime_context={},
        timeout_seconds=20,
    )
    assert time.monotonic() - started < 10
    assert invalid["outcome"] == "unknown" and invalid["retryable"] is False
    assert invalid["error_code"] == "tool_result_transport_failed"
    assert invalid["exception_type"] == "TypeError" and invalid["failure_stage"] == failure_stage
    assert invalid["reconciliation_required"] is True
    assert "exception_hint" not in str(invalid)
    assert "do-not-export-this-secret" not in str(invalid)


@pytest.mark.parametrize("cleanup_error", [FileNotFoundError, PermissionError])
def test_cleanup_races_preserve_results_and_unresolved_cleanup_blocks_reuse(
    monkeypatch, cleanup_error
):
    from app.application.agent_orchestrator import tool_process

    remove = tool_process.shutil.rmtree

    def raced_cleanup(folder, *, onerror):
        remove(folder, onerror=onerror)
        onerror(os.unlink, folder, (cleanup_error, cleanup_error("cleanup race"), None))

    monkeypatch.setattr(tool_process.shutil, "rmtree", raced_cleanup)
    executor = FixtureExecutor()
    result = execute_with_tool_deadline(
        executor, _step(), runtime_context={"tenant_id": 9}, timeout_seconds=5
    )
    if cleanup_error is FileNotFoundError:
        assert result["success"] and result["tenant"] == 9
        assert not getattr(executor, "_tool_cleanup_failed", False)
    else:
        assert result["outcome"] == "unknown"
        assert executor._tool_cleanup_failed
        again = execute_with_tool_deadline(executor, _step(), runtime_context={}, timeout_seconds=5)
        assert again["error_code"] == "tool_cleanup_unresolved"


def _route_receipt_client(owner="a", revision="r1"):
    from app.domain.shared_services.conversation.modstore_adapter import (
        ModstoreOpenAICompatibleClient,
        ModstorePlatformAdapter,
    )

    adapter = ModstorePlatformAdapter(
        platform_url="https://fixture.invalid", auth_token=f"fake-{owner}"
    )
    adapter.default_provider, adapter.default_model = "xiaomi", "flash"
    route = {
        "provider": "xiaomi",
        "model": "flash",
        "route_source": "platform_default",
        "key_source": "platform",
        "config_revision": revision,
    }
    snapshot = {**route, "route_token": f"fake-route-token-{revision}", "route_state": "selected"}
    adapter._route_snapshots[(adapter._connection(), ("xiaomi", "flash"))] = snapshot
    return ModstoreOpenAICompatibleClient(adapter), route, snapshot


@pytest.mark.parametrize("invalid_result", [False, True])
@pytest.mark.parametrize("action", ["route_receipt", "route_receipt_async"])
def test_spawned_tool_route_receipt_returns_to_the_original_request(invalid_result, action):
    from app.infrastructure.llm.client import llm_client_scope

    client, route, _ = _route_receipt_client()
    with llm_client_scope(client, "xiaomi/flash"):
        result = execute_with_tool_deadline(
            FixtureExecutor(),
            _step(
                action,
                receipt={
                    **route,
                    "route_state": "completed",
                    "api_key": "fake-private",
                    "route_token": "private-token",
                },
                invalid_result=invalid_result,
            ),
            runtime_context={},
            timeout_seconds=10,
        )
    assert client.adapter.last_route_metadata == {**route, "route_state": "completed"}
    assert result.get("outcome") == "unknown" if invalid_result else result["success"] is True
    assert "route_metadata" not in result  # Route receipt is outside the tool result protocol.


@pytest.mark.parametrize("failure", ["account", "snapshot", "receipt"])
def test_worker_metadata_cannot_attach_to_another_account_or_rotated_snapshot(failure):
    from app.infrastructure.llm import client as routing

    original, route, _ = _route_receipt_client()
    with routing.llm_client_scope(original, "xiaomi/flash"):
        captured = routing.capture_worker_llm_scope()
    current, _, snapshot = _route_receipt_client(owner="b" if failure == "account" else "a")
    if failure == "snapshot":
        snapshot["route_token"] = "different-snapshot"
    receipt = {**route, **({"config_revision": "r2"} if failure == "receipt" else {})}
    with routing.llm_client_scope(current, "xiaomi/flash"):
        routing.record_worker_route_metadata(receipt, captured)
    assert current.adapter.last_route_metadata == {}


def test_worker_metadata_inspection_never_instantiates_an_unused_client():
    from unittest.mock import Mock

    from app.infrastructure.llm import client as routing

    factory = Mock(side_effect=AssertionError("must remain lazy"))
    with routing.llm_client_factory_scope(factory):
        assert routing.scoped_route_metadata() == {}
        routing.record_worker_route_metadata({"provider": "xiaomi"}, {"kind": "modstore"})
    factory.assert_not_called()


@pytest.mark.parametrize("state", ["selected", "completed", "failed"])
def test_worker_metadata_preserves_state_separately_from_snapshot_identity(state):
    from app.infrastructure.llm import client as routing

    client, route, _ = _route_receipt_client()
    with routing.llm_client_scope(client, "xiaomi/flash"):
        captured = routing.capture_worker_llm_scope()
        key = (client.adapter._connection(), ("xiaomi", "flash"))
        client.adapter._route_snapshots[key] = {
            **client.adapter._route_snapshots[key],
            "route_state": "failed",
        }
        receipt = {**route, "route_state": state}
        routing.record_worker_route_metadata(receipt, captured)
    assert client.adapter.last_route_metadata == receipt


def test_worker_result_file_contains_only_public_route_identity(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from app.application.agent_orchestrator import tool_process
    from app.infrastructure.llm import client as routing

    client, route, _ = _route_receipt_client()
    monkeypatch.setattr(tool_process.os, "setsid", lambda: None, raising=False)
    monkeypatch.setattr(routing, "restore_worker_llm_client", lambda _: (client, "xiaomi/flash"))
    try:
        import resource
    except ImportError:
        resource = None
    cpu_before = resource.getrlimit(resource.RLIMIT_CPU) if resource else None
    payload = json.dumps(
        {
            "step": _step(
                "route_receipt",
                receipt={**route, "route_token": "private-token", "api_key_masked": "private-mask"},
            ).to_dict(),
            "context": {},
        }
    )
    tool_process._worker(
        FixtureExecutor,
        payload,
        str(tmp_path),
        Mock(),
        Mock(),
        time.monotonic() + 5,
        {},
    )
    encoded = (tmp_path / "result").read_text()
    assert json.loads(encoded)["llm_route_metadata"] == route
    assert "private-token" not in encoded and "private-mask" not in encoded
    if resource is not None:
        assert resource.getrlimit(resource.RLIMIT_CPU) == cpu_before


@pytest.mark.parametrize(
    ("action", "stage"),
    [("raised_error", "tool_execution"), ("invalid_result", "result_encoding")],
)
def test_worker_failure_report_distinguishes_execute_from_encode(tmp_path, action, stage):
    from unittest.mock import Mock

    from app.application.agent_orchestrator.tool_process import _worker

    control = Mock()
    payload = json.dumps({"step": _step(action).to_dict(), "context": {}})
    _worker(
        FixtureExecutor,
        payload,
        str(tmp_path),
        control,
        Mock(),
        time.monotonic() + 5,
        initialize=False,
    )
    encoded = (tmp_path / "result").read_text()
    control.send_bytes.assert_called_with(b"d")
    assert "do-not-export-this-secret" not in encoded
    assert json.loads(encoded)["output"] == {
        "success": False,
        "outcome": "unknown",
        "error_code": "tool_result_transport_failed",
        "failure_stage": stage,
        "exception_type": "TypeError",
        "retryable": False,
        "reconciliation_required": True,
    }


def test_finance_writes_restore_the_task_tenant():
    from app.application.agent_orchestrator.tool_executor import _SQL_TENANT_SCOPED_TOOL_IDS

    assert "finance" in _SQL_TENANT_SCOPED_TOOL_IDS
    assert "excel_analysis" in _SQL_TENANT_SCOPED_TOOL_IDS
    assert "employee" in _SQL_TENANT_SCOPED_TOOL_IDS


def _host_refusal_context(step):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    return {
        "run_id": "original-run",
        "step_id": step.step_id,
        "node_id": step.node_id,
        "call_id": "original-call",
        "input_sha256": canonical_hash(step.params),
        "idempotency_key": "original-idempotency",
    }


def _refuse_before_dispatch(monkeypatch):
    from app.utils.resilience import rate_limiter

    monkeypatch.setattr(rate_limiter, "ensure_rate_limit_backend", lambda: None)
    monkeypatch.setattr(
        rate_limiter, "check_rate_limit", lambda *args, **kwargs: {"allowed": False}
    )


def test_host_refusal_scope_rejects_tool_objects_foreign_calls_and_late_unknown(monkeypatch):
    from app.application.agent_orchestrator.tool_executor import (
        _pre_dispatch_refusal,
        capture_host_refusal,
        host_refusal_matches,
    )

    _refuse_before_dispatch(monkeypatch)
    step, executor = _step(), AgentToolExecutor()
    context = _host_refusal_context(step)
    with capture_host_refusal(step, context, executor=executor) as proof:
        fake = _pre_dispatch_refusal({"success": False, "error_code": "tool_rate_limited"})
        assert not host_refusal_matches(proof, step, context, fake)
        output = executor.execute(step, runtime_context=context)
        assert host_refusal_matches(proof, step, context, output)
        for key in ("run_id", "step_id", "node_id", "call_id", "input_sha256", "idempotency_key"):
            assert not host_refusal_matches(proof, step, {**context, key: "foreign"}, output)
        assert not host_refusal_matches(proof, _step(other=True), context, output)

        class ToolObject(dict):
            host_refusal = True

        assert not host_refusal_matches(proof, step, context, ToolObject(output))
        assert not host_refusal_matches(proof, step, context, {**output, "outcome": "unknown"})
        assert not host_refusal_matches(
            proof, step, context, {**output, "reconciliation_required": True}
        )


@pytest.mark.parametrize(
    "override",
    ["execute", "execute_with_deadline", "instance_deadline", "class_execute", "class_deadline"],
)
def test_custom_executor_cannot_borrow_original_host_refusal_after_its_own_io(
    monkeypatch, override
):
    from types import MethodType

    from app.application.agent_orchestrator.tool_executor import (
        capture_host_refusal,
        host_refusal_matches,
    )

    _refuse_before_dispatch(monkeypatch)
    original_execute = AgentToolExecutor.execute
    effects = []

    def borrowed(self, step, *, runtime_context, deadline_monotonic=None):
        output = original_execute(self, step, runtime_context=runtime_context)
        effects.append("custom executor I/O")
        return output

    if override in {"execute", "execute_with_deadline"}:
        custom = type("CustomExecutor", (AgentToolExecutor,), {override: borrowed})
        executor = custom()
    else:
        executor = AgentToolExecutor()
        if override == "instance_deadline":
            monkeypatch.setattr(executor, "execute_with_deadline", MethodType(borrowed, executor))
        else:
            monkeypatch.setattr(
                AgentToolExecutor,
                "execute" if override == "class_execute" else "execute_with_deadline",
                borrowed,
            )
    step = _step()
    context = _host_refusal_context(step)
    with capture_host_refusal(step, context, executor=executor) as proof:
        output = (
            executor.execute(step, runtime_context=context)
            if override in {"execute", "class_execute"}
            else executor.execute_with_deadline(
                step, runtime_context=context, deadline_monotonic=time.monotonic() + 5
            )
        )
        assert effects == ["custom executor I/O"]
        assert output["execution"] == {"outcome": "not_executed", "committed": False}
        assert not host_refusal_matches(proof, step, context, output)


@pytest.mark.parametrize("invalid", ["missing", "committed", "started"])
def test_host_refusal_requires_explicit_original_no_effect_even_with_matching_hash(
    monkeypatch, invalid
):
    from copy import deepcopy

    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.tool_executor import (
        capture_host_refusal,
        host_refusal_matches,
    )

    _refuse_before_dispatch(monkeypatch)
    step, executor = _step(), AgentToolExecutor()
    context = _host_refusal_context(step)
    with capture_host_refusal(step, context, executor=executor) as proof:
        output = executor.execute(step, runtime_context=context)
        invalid_output = deepcopy(output)
        if invalid == "missing":
            invalid_output.pop("execution")
        elif invalid == "committed":
            invalid_output["execution"]["committed"] = True
        else:
            invalid_output["execution"]["outcome"] = "completed"
        candidate = {
            **proof,
            "proof": {**proof["proof"], "output_sha256": canonical_hash(invalid_output)},
        }
        assert not host_refusal_matches(candidate, step, context, invalid_output)


def test_original_method_reentry_and_envelope_cannot_reopen_a_closed_host_window(monkeypatch):
    from copy import deepcopy

    from app.application.agent_orchestrator.tool_executor import (
        _close_host_refusal_window,
        _restore_host_refusal,
        capture_host_refusal,
        host_refusal_matches,
    )

    _refuse_before_dispatch(monkeypatch)
    step, executor = _step(), AgentToolExecutor()
    context = _host_refusal_context(step)
    with capture_host_refusal(step, context, executor=executor) as proof:
        output = executor.execute(step, runtime_context=context)
        original = deepcopy(proof["proof"])
        assert host_refusal_matches(proof, step, context, output)
        _close_host_refusal_window()
        later = executor.execute(step, runtime_context=context)
        assert proof["closed"] is True
        assert not host_refusal_matches(proof, step, context, later)
        _restore_host_refusal(original, step, context, output, executor=executor)
        assert proof["proof"] is None


class ForgedHostRefusalExecutor(AgentToolExecutor):
    def execute(self, step, *, runtime_context):
        from app.application.agent_orchestrator.tool_executor import _pre_dispatch_refusal

        output = _pre_dispatch_refusal({"success": False, "error_code": "tool_rate_limited"})
        return {**output, "host_refusal": {"identity": runtime_context, "accepted": True}}


@pytest.mark.parametrize("forged", [False, True])
def test_owned_worker_transfers_only_original_host_refusal_evidence(forged):
    from app.application.agent_orchestrator.tool_executor import (
        capture_host_refusal,
        host_refusal_matches,
    )

    # This uses the shipped process transport; no synchronous local fixture.
    executor = ForgedHostRefusalExecutor() if forged else AgentToolExecutor()
    step = _step()
    context = _host_refusal_context(step)
    with capture_host_refusal(step, context, executor=executor) as proof:
        output = execute_with_tool_deadline(
            executor, step, runtime_context=context, timeout_seconds=10
        )
        assert output.get("outcome") != "unknown", output
        assert output["success"] is False
        assert host_refusal_matches(proof, step, context, output) is not forged
