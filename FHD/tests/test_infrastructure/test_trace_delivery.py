"""Real disk/SDK boundary checks; simulated collectors never certify production."""

from __future__ import annotations

import json
import os
import time
from unittest.mock import MagicMock

import pytest
from opentelemetry.sdk.trace.export import SpanExportResult

from app.infrastructure.llm import trace_delivery
from app.infrastructure.llm.trace_store import TraceStore


def _span(span_id="b" * 16, **attributes):
    return {
        "trace_id": "a" * 32,
        "span_id": span_id,
        "parent_span_id": "c" * 16,
        "name": "chat",
        "start_time": 1000.0,
        "end_time": 1001.0,
        "duration_ms": 1000.0,
        "status": "ok",
        "attributes": attributes,
        "events": [],
    }


@pytest.fixture
def stores(monkeypatch, tmp_path):
    monkeypatch.setenv("XCAGI_OTLP_ENDPOINT", "https://collector.invalid")
    monkeypatch.setenv("XCAGI_OTLP_EXPORT_AUTHORIZED", "1")
    monkeypatch.delenv("XCAGI_OTLP_CONTENT_AUTHORIZED", raising=False)
    created = []

    def create(success=True):
        store = TraceStore(tmp_path)
        exporter = MagicMock()
        exporter.export.return_value = (
            SpanExportResult.SUCCESS if success else SpanExportResult.FAILURE
        )
        monkeypatch.setattr(store, "_get_otlp_exporter", lambda endpoint: exporter)
        created.append(store)
        return store, exporter

    yield create
    for store in created:
        store.stop()


@pytest.mark.parametrize(
    "endpoint,authorized,reason",
    [
        ("http://127.0.0.1:4318", True, "configured"),
        ("http://[::1]:4318", True, "configured"),
        ("https://collector.example", False, "export_authorization_required"),
        ("http://10.0.0.1:4318", False, "export_authorization_required"),
        ("https://user:secret@collector.example", False, "invalid_endpoint"),
        ("https://collector.example/?token=secret", False, "invalid_endpoint"),
    ],
)
def test_discovery_never_grants_external_egress(monkeypatch, endpoint, authorized, reason):
    monkeypatch.setenv("XCAGI_OTLP_ENDPOINT", endpoint)
    monkeypatch.delenv("XCAGI_OTLP_EXPORT_AUTHORIZED", raising=False)
    policy = trace_delivery.delivery_policy()
    assert policy["authorized"] is authorized
    assert policy["reason"] == reason


@pytest.mark.parametrize(
    ("setting", "configured", "expected"),
    [
        (
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
            "http://127.0.0.1:4318/custom/trace",
            "http://127.0.0.1:4318/custom/trace",
        ),
        (
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "http://127.0.0.1:4318/prefix/",
            "http://127.0.0.1:4318/prefix/v1/traces",
        ),
        (
            "XCAGI_OTLP_ENDPOINT",
            "http://127.0.0.1:4318/v1/traces",
            "http://127.0.0.1:4318/v1/traces",
        ),
    ],
)
def test_standard_endpoint_preserves_exact_signal_path(monkeypatch, setting, configured, expected):
    for key in (
        "XCAGI_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(setting, configured)
    assert trace_delivery.delivery_policy()["endpoint"] == expected
    exporter = TraceStore()._get_otlp_exporter(expected)
    try:
        assert exporter._endpoint == expected
    finally:
        exporter.shutdown()


def test_persisted_failure_recovers_after_restart_without_a_new_span(stores, tmp_path):
    first, failed = stores(False)
    first.record(_span())
    first.flush()
    assert failed.export.call_count == 1
    assert len(list(tmp_path.rglob("*.pending"))) == 1
    first.stop()
    second, recovered = stores()
    second.start()
    second.flush()
    sent = recovered.export.call_args.args[0][0]
    assert sent.context.trace_id == int("a" * 32, 16)
    assert sent.context.span_id == int("b" * 16, 16)
    assert sent.parent.span_id == int("c" * 16, 16)
    assert not list(tmp_path.rglob("*.pending"))
    second.record(_span())
    second.flush()
    assert recovered.export.call_count == 1


def test_authorization_revocation_blocks_buffer_replay(stores, monkeypatch):
    store, exporter = stores(False)
    store.record(_span())
    store.flush()
    monkeypatch.setenv("XCAGI_OTLP_EXPORT_AUTHORIZED", "0")
    exporter.export.return_value = SpanExportResult.SUCCESS
    store.flush()
    assert exporter.export.call_count == 1
    assert store.delivery_health()["pending"] == 1
    monkeypatch.setenv("XCAGI_OTLP_EXPORT_AUTHORIZED", "1")
    store.flush()
    assert exporter.export.call_count == 2
    assert store.delivery_health()["pending"] == 0


def test_pending_content_is_sanitized_and_permission_is_rechecked(stores, monkeypatch):
    monkeypatch.setenv("XCAGI_OTLP_CONTENT_AUTHORIZED", "1")
    store, exporter = stores(False)
    store.record(
        _span(
            **{
                "prompt": "private-business-value",
                "password": "plain-secret",
                "gen_ai.request.model": "test",
                "xcagi.tenant_id": "42",
            }
        )
    )
    store.flush()
    monkeypatch.setenv("XCAGI_OTLP_CONTENT_AUTHORIZED", "0")
    exporter.export.return_value = SpanExportResult.SUCCESS
    store.flush()
    sent = exporter.export.call_args.args[0][0]
    encoded = json.dumps(dict(sent.attributes))
    assert "private-business-value" not in encoded and "plain-secret" not in encoded
    assert "sha256" in encoded
    assert sent.attributes["xcagi.tenant_id"] == "42"


def test_buffer_quota_is_observable_and_never_erases_local_evidence(stores, monkeypatch):
    monkeypatch.setattr(trace_delivery, "MAX_PENDING", 1)
    store, exporter = stores(False)
    store.record(_span())
    store.record(_span("d" * 16))
    store.flush()
    health = store.delivery_health()
    assert health["pending"] == 1 and health["dropped"] == 1
    assert len(store.query()) == 2


def test_conflicting_identity_keeps_original_projection(stores):
    store, exporter = stores(False)
    store.record(_span(**{"gen_ai.request.model": "first"}))
    store.record(_span(**{"gen_ai.request.model": "conflict"}))
    store.flush()
    sent = exporter.export.call_args.args[0][0]
    assert sent.attributes["gen_ai.request.model"] == "first"
    assert store.delivery_health()["dropped"] == 1


def test_tenant_filter_does_not_leak_unattributed_or_other_tenant_spans(stores):
    store, _ = stores()
    store.record(_span(**{"xcagi.tenant_id": "one"}))
    store.record(_span("d" * 16, **{"xcagi.tenant_id": "two"}))
    store.record(_span("e" * 16))
    store.flush()
    assert [row["span_id"] for row in store.query(tenant_id="one")] == ["b" * 16]
    assert store.query(tenant_id="missing") == []


def test_old_buffer_is_not_sent_to_a_new_collector(stores, monkeypatch):
    old, first = stores(False)
    old.record(_span())
    old.flush()
    old.stop()
    monkeypatch.setenv("XCAGI_OTLP_ENDPOINT", "https://another.invalid")
    changed, second = stores()
    changed.start()
    changed.flush()
    second.export.assert_not_called()


def test_unset_span_is_not_reported_as_failure_and_event_secrets_are_redacted():
    store = TraceStore()
    item = _span()
    item["events"] = [{"name": "failure password=PRIVATE_EVENT_SECRET", "timestamp": 1000.5}]
    projection = trace_delivery.span_projection(store._readable_span(item))
    assert projection["status"] == "ok"
    assert "PRIVATE_EVENT_SECRET" not in projection["events"][0]["name"]


def test_revocation_during_buffer_decode_prevents_dispatch(stores, monkeypatch):
    store, exporter = stores(False)
    store.record(_span())
    store.flush()
    delivery = store._otlp_processor.delivery
    decode = delivery.decode

    def revoke(item):
        result = decode(item)
        monkeypatch.setenv("XCAGI_OTLP_EXPORT_AUTHORIZED", "0")
        return result

    delivery.decode = revoke
    exporter.export.reset_mock()
    assert delivery.export(()) == SpanExportResult.FAILURE
    exporter.export.assert_not_called()
    assert delivery.health()["pending"] == 1


def test_content_revocation_during_decode_removes_prepared_plaintext(stores, monkeypatch):
    monkeypatch.setenv("XCAGI_OTLP_CONTENT_AUTHORIZED", "1")
    store, exporter = stores(False)
    store.record(_span(prompt="PRIVATE_PREPARED_CONTENT"))
    store.flush()
    delivery = store._otlp_processor.delivery
    decode = delivery.decode

    def revoke(item):
        result = decode(item)
        monkeypatch.setenv("XCAGI_OTLP_CONTENT_AUTHORIZED", "0")
        return result

    delivery.decode = revoke
    exporter.export.return_value = SpanExportResult.SUCCESS
    assert delivery.export(()) == SpanExportResult.SUCCESS
    assert "PRIVATE_PREPARED_CONTENT" not in repr(exporter.export.call_args.args[0][0].attributes)


@pytest.mark.parametrize("corruption", ["json", "identity"])
def test_corrupt_buffer_does_not_starve_valid_spans(stores, tmp_path, corruption):
    store, exporter = stores(False)
    store.record(_span())
    store.record(_span("d" * 16))
    store.flush()
    paths = sorted(tmp_path.rglob("*.pending"))
    corrupt = paths[0]
    if corruption == "json":
        corrupt.write_text("broken-json", encoding="utf-8")
    else:
        item = json.loads(corrupt.read_text(encoding="utf-8"))
        item["span_id"] = "f" * 16
        corrupt.write_text(json.dumps(item), encoding="utf-8")
    os.utime(corrupt, (1, 1))
    exporter.export.reset_mock()
    exporter.export.return_value = SpanExportResult.SUCCESS
    store.flush()
    assert len(exporter.export.call_args.args[0]) == 1
    assert not list(tmp_path.rglob("*.pending"))
    assert len(list(tmp_path.rglob("*.invalid"))) == 1
    assert store.delivery_health()["dropped"] == 1


def test_restart_drains_multiple_disk_batches_and_recovers_last_success(stores, tmp_path):
    first, _ = stores(False)
    first._max_batch = 1
    first.record(_span())
    first.record(_span("d" * 16))
    first.record(_span("e" * 16))
    first.flush()
    first.stop()
    restarted, exporter = stores(True)
    restarted._max_batch = 1
    restarted.start()
    assert restarted._otlp_processor.force_flush(1000)
    assert exporter.export.call_count == 3
    assert not list(tmp_path.rglob("*.pending"))
    recorded = restarted.delivery_health()["last_success"]
    restarted.stop()
    third, _ = stores(True)
    third.start()
    assert third.delivery_health()["last_success"] == recorded > 0


def test_quarantine_has_bounded_count_and_bytes(stores, monkeypatch):
    store, _ = stores(False)
    store.start()
    delivery = store._otlp_processor.delivery
    monkeypatch.setattr(trace_delivery, "MAX_QUARANTINE_FILES", 2)
    monkeypatch.setattr(trace_delivery, "MAX_QUARANTINE_BYTES", 64)
    for index in range(5):
        path = delivery.base / f"corrupt-{index}.pending"
        path.write_text("bad", encoding="utf-8")
        delivery._quarantine(path)
    kept = list(delivery.base.glob("*.invalid"))
    assert len(kept) <= 2 and sum(item.stat().st_size for item in kept) <= 64
    assert delivery.dropped == 5


@pytest.mark.parametrize("telemetry_fails", [False, True])
def test_existing_idle_dispatcher_observer_maintains_delivery_without_blocking_diagnosis(
    monkeypatch, telemetry_fails
):
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    observed = []

    def maintenance():
        observed.append("telemetry")
        if telemetry_fails:
            raise OSError("collector unavailable")

    monkeypatch.setattr("app.infrastructure.llm.trace_store.maintain_trace_delivery", maintenance)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_diagnostics.scan_agent_diagnostics",
        lambda **kwargs: observed.append("diagnosis"),
    )
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    dispatcher._recover_outcomes()
    dispatcher._diagnose_runs()
    try:
        dispatcher._outcome_workers["telemetry"].thread.join(timeout=3)
        dispatcher._diagnostic_worker.join(timeout=3)
        assert sorted(observed) == ["diagnosis", "telemetry"]
    finally:
        dispatcher.stop()


def test_authorized_real_http_failure_and_restart_preserve_identity(tmp_path, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    seen, response = [], [400]

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(ExportTraceServiceRequest.FromString(data))
            self.send_response(response[0])
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setenv("XCAGI_OTLP_ENDPOINT", f"http://127.0.0.1:{server.server_port}")
    first, restarted = TraceStore(tmp_path), TraceStore(tmp_path)
    try:
        first.record(_span())
        first.flush()
        assert first.delivery_health()["pending"] == 1
        first.stop()
        response[0] = 200
        restarted.start()
        restarted.flush()
        restarted.flush()
        assert len(seen) == 2
        spans = [request.resource_spans[0].scope_spans[0].spans[0] for request in seen]
        assert spans[0].trace_id == spans[1].trace_id
        assert spans[0].span_id == spans[1].span_id
        assert restarted.delivery_health()["pending"] == 0
    finally:
        first.stop()
        restarted.stop()
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
