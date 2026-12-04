"""Authorized, durable delivery for the existing OTel transport, never task state.

The pinned SDK still owns batching, OTLP encoding and HTTP retries. This adapter
keeps its sanitized export projection until acknowledgement. Ambiguous remote
acknowledgements may resend the same trace/span IDs; consumers must deduplicate
those identities. SQL run/audit evidence is independent of this bounded spool.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from filelock import FileLock, Timeout
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import StatusCode

from app.security.log_redaction import redact_log_text
from app.utils.deployment import env_flag
from app.utils.operational_errors import BOUNDARY_ERRORS

MAX_PENDING = 2000
MAX_BUFFER_BYTES = 64 * 1024 * 1024
MAX_QUARANTINE_FILES = 16
MAX_QUARANTINE_BYTES = 4 * 1024 * 1024


def delivery_policy() -> dict[str, Any]:
    """Discover explicit collectors without probing a network or granting egress."""
    setting = next(
        (
            key
            for key in (
                "XCAGI_OTLP_ENDPOINT",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
                "OTEL_EXPORTER_OTLP_ENDPOINT",
            )
            if os.environ.get(key, "").strip()
        ),
        "",
    )
    endpoint = os.environ[setting].strip() if setting else ""
    result = {"endpoint": endpoint, "authorized": False, "scope": "local", "reason": "local_only"}
    if not endpoint:
        return result
    try:
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("invalid collector")
        _ = parsed.port
        try:
            loopback = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            loopback = parsed.hostname.lower() == "localhost"
        result["scope"] = "local" if loopback else "external"
        result["authorized"] = loopback or env_flag("XCAGI_OTLP_EXPORT_AUTHORIZED")
        result["reason"] = "configured" if result["authorized"] else "export_authorization_required"
        # The signal-specific standard setting is an exact URL. Only base
        # settings need the path; the resolved destination also keys the spool.
        if setting != "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT":
            endpoint = endpoint.rstrip("/")
            if not endpoint.endswith("/v1/traces"):
                endpoint += "/v1/traces"
        result["endpoint"] = endpoint
    except ValueError:
        result["reason"] = "invalid_endpoint"
    return result


def _safe_value(value: Any, key: str = "") -> Any:
    # Content approval is separate from collector approval. Credentials are
    # always masked, including when content export has explicitly been allowed.
    if any(
        part in key.lower()
        for part in ("password", "secret", "authorization", "api_key", "cookie", "access_token")
    ):
        return "<redacted>"
    private = any(
        part in key.lower()
        for part in (
            "content",
            "prompt",
            "completion",
            "arguments",
            "reasoning",
            "message",
            "stack",
            "text",
        )
    )
    if private and not env_flag("XCAGI_OTLP_CONTENT_AUTHORIZED"):
        if isinstance(value, str) and value.startswith("{"):
            try:
                descriptor = json.loads(value)
                if isinstance(descriptor, dict) and set(descriptor) <= {"len", "sha256"}:
                    return descriptor
            except json.JSONDecodeError:
                pass
        if isinstance(value, Mapping) and set(value) <= {"len", "sha256"}:
            return dict(value)
        text = json.dumps(value, ensure_ascii=False, default=str)
        return {"len": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}
    if isinstance(value, Mapping):
        return {str(k): _safe_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_value(v, key) for v in value]
    return redact_log_text(value)[:4096] if isinstance(value, str) else value


def span_projection(span: ReadableSpan) -> dict[str, Any]:
    context = span.context
    assert context is not None
    return {
        "trace_id": format(context.trace_id, "032x"),
        "span_id": format(context.span_id, "016x"),
        "parent_span_id": format(span.parent.span_id, "016x") if span.parent else None,
        "trace_flags": format(context.trace_flags, "02x"),
        "trace_state": context.trace_state.to_header(),
        "name": redact_log_text(span.name)[:256],
        "start_time": (span.start_time or 0) / 1_000_000_000,
        "end_time": (span.end_time or 0) / 1_000_000_000,
        "status": "cancelled"
        if (span.attributes or {}).get("xcagi.cancelled")
        else "error"
        if span.status.status_code == StatusCode.ERROR
        else "ok",
        "attributes": _safe_value(dict(span.attributes or {})),
        "events": [
            {
                "name": redact_log_text(event.name)[:256],
                "timestamp": event.timestamp / 1_000_000_000,
                "attributes": _safe_value(dict(event.attributes or {})),
            }
            for event in span.events
        ],
    }


def _write(path: Path, value: Any) -> None:
    """Replace only this delivery checkpoint after fsync; readers never see halves."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".delivery-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class _DeliveryExporter(SpanExporter):
    def __init__(
        self,
        base: Path,
        endpoint: str,
        exporter: SpanExporter,
        decode: Callable[[dict[str, Any]], ReadableSpan | None],
        batch: int,
    ) -> None:
        self.endpoint, self.exporter, self.decode, self.batch = endpoint, exporter, decode, batch
        self.base = base / "otlp-buffer" / hashlib.sha256(endpoint.encode()).hexdigest()[:24]
        self.base.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = FileLock(str(self.base / "spool.lock"), timeout=0.1)
        self.delivery_lock = FileLock(str(self.base / "delivery.lock"), timeout=0)
        self.last_success = 0.0
        self.last_attempt = 0.0
        self.failures = self.dropped = 0
        self.last_error = ""

    def _acknowledged(self) -> dict[str, Any]:
        path = self.base / "acknowledged.json"
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid delivery checkpoint")
        return data

    def enqueue(self, span: ReadableSpan) -> bool:
        if not span.context or not span.context.trace_flags.sampled:
            return False
        item = span_projection(span)
        identity = hashlib.sha256(f"{item['trace_id']}:{item['span_id']}".encode()).hexdigest()
        path = self.base / f"{identity}.pending"
        with self.lock:
            if identity in self._acknowledged():
                return False
            if path.exists():
                if json.loads(path.read_text(encoding="utf-8")) != item:
                    self.dropped += 1
                    self.last_error = "span_identity_conflict"
                    return False
                return True
            # This spool is telemetry only. Its quota never truncates SQL audits.
            files = list(self.base.glob("*.pending"))
            size = len(json.dumps(item, ensure_ascii=False).encode())
            if (
                len(files) >= MAX_PENDING
                or sum(p.stat().st_size for p in files) + size > MAX_BUFFER_BYTES
            ):
                self.dropped += 1
                self.last_error = "export_buffer_full"
                return False
            _write(path, item)
        return True

    def _quarantine(self, path: Path) -> None:
        """Isolate corrupt derived telemetry within a strict diagnostic quota."""
        os.replace(path, path.with_suffix(".invalid"))
        self.dropped += 1
        self.last_error = "invalid_buffered_span"
        files = sorted(
            self.base.glob("*.invalid"), key=lambda item: item.stat().st_mtime, reverse=True
        )
        size = 0
        for index, item in enumerate(files):
            size += item.stat().st_size
            if index >= MAX_QUARANTINE_FILES or size > MAX_QUARANTINE_BYTES:
                item.unlink(missing_ok=True)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        # The SDK batch is only a wakeup; the disk projection survives its queue
        # overflow, an exporter failure, process exit and a later application start.
        policy = delivery_policy()
        if not policy["authorized"] or policy["endpoint"] != self.endpoint:
            self.last_error = "export_authorization_revoked"
            return SpanExportResult.FAILURE
        try:
            with self.delivery_lock:
                content_authorized = env_flag("XCAGI_OTLP_CONTENT_AUTHORIZED")
                with self.lock:
                    acknowledged = self._acknowledged()
                    paths = sorted(self.base.glob("*.pending"), key=lambda p: p.stat().st_mtime)
                    pending = []
                    for path in paths[: self.batch]:
                        if path.stem in acknowledged:
                            path.unlink(missing_ok=True)
                            continue
                        try:
                            item = json.loads(path.read_text(encoding="utf-8"))
                            identity = hashlib.sha256(
                                f"{item['trace_id']}:{item['span_id']}".encode()
                            ).hexdigest()
                            if identity != path.stem:
                                raise ValueError("buffered span identity changed")
                            item["attributes"] = _safe_value(item.get("attributes", {}))
                            for event in item.get("events", []):
                                event["name"] = redact_log_text(event["name"])[:256]
                                event["attributes"] = _safe_value(event.get("attributes", {}))
                            decoded = self.decode(item)
                            if decoded is None:
                                raise ValueError("invalid buffered span")
                        except (ValueError, TypeError, KeyError, UnicodeError):
                            self._quarantine(path)
                            continue
                        pending.append((path, decoded))
                if not pending:
                    return SpanExportResult.SUCCESS
                if content_authorized and not env_flag("XCAGI_OTLP_CONTENT_AUTHORIZED"):
                    sanitized = []
                    for path, span in pending:
                        decoded = self.decode(span_projection(span))
                        if decoded is None:
                            self.last_error = "invalid_buffered_span"
                            return SpanExportResult.FAILURE
                        sanitized.append((path, decoded))
                    pending = sanitized
                # Lock contention and disk decoding may outlive a revocation.
                # Recheck immediately before starting the external request.
                policy = delivery_policy()
                if not policy["authorized"] or policy["endpoint"] != self.endpoint:
                    self.last_error = "export_authorization_revoked"
                    return SpanExportResult.FAILURE
                self.last_attempt = time.monotonic()
                result = self.exporter.export(tuple(span for _, span in pending))
                if result != SpanExportResult.SUCCESS:
                    self.failures += 1
                    self.last_error = "collector_unavailable"
                    return SpanExportResult.FAILURE
                self.last_success, self.last_error = time.time(), ""
                with self.lock:
                    acknowledged = self._acknowledged()
                    acknowledged.update({p.stem: self.last_success for p, _ in pending})
                    # Deduplication checkpoint has a bounded retention window.
                    acknowledged = dict(sorted(acknowledged.items(), key=lambda p: p[1])[-10000:])
                    _write(self.base / "acknowledged.json", acknowledged)
                    for path, _ in pending:
                        path.unlink(missing_ok=True)
                return SpanExportResult.SUCCESS
        except Timeout:
            return SpanExportResult.FAILURE
        except BOUNDARY_ERRORS as exc:
            self.failures += 1
            self.last_error = type(exc).__name__
            return SpanExportResult.FAILURE

    def health(self) -> dict[str, Any]:
        with self.lock:
            files = list(self.base.glob("*.pending"))
            oldest = min((p.stat().st_mtime for p in files), default=time.time())
            acknowledged = self._acknowledged()
            persisted_success = max(
                (
                    float(value)
                    for value in acknowledged.values()
                    if isinstance(value, (float, int))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                ),
                default=0.0,
            )
        return {
            "pending": len(files),
            "oldest_pending_seconds": max(0, time.time() - oldest),
            "last_success": max(self.last_success, persisted_success),
            "failures": self.failures,
            "dropped": self.dropped,
            "error": self.last_error,
        }

    def shutdown(self) -> None:
        self.exporter.shutdown()


class BufferedSpanProcessor(SpanProcessor):
    """Persist before returning from on_end; use the existing SDK batch worker."""

    def __init__(
        self,
        base: Path,
        endpoint: str,
        exporter: SpanExporter,
        decode: Callable[[dict[str, Any]], ReadableSpan | None],
        batch: int,
    ) -> None:
        self.delivery = _DeliveryExporter(base, endpoint, exporter, decode, batch)
        self.processor = BatchSpanProcessor(
            self.delivery,
            max_queue_size=2000,
            max_export_batch_size=batch,
            schedule_delay_millis=1000,
        )

    def on_end(self, span: ReadableSpan) -> None:
        try:
            if self.delivery.enqueue(span):
                self.processor.on_end(span)
        except BOUNDARY_ERRORS as exc:
            self.delivery.dropped += 1
            self.delivery.last_error = type(exc).__name__

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        deadline = time.monotonic() + max(0, timeout_millis) / 1000
        previous_attempt = self.delivery.last_attempt
        flushed = self.processor.force_flush(timeout_millis)
        # Empty SDK queues must still retry data persisted by a previous process.
        if not flushed or (
            self.delivery.last_attempt != previous_attempt and self.delivery.last_error
        ):
            return False
        while time.monotonic() < deadline:
            if not self.delivery.health()["pending"]:
                return True
            if self.delivery.export(()) != SpanExportResult.SUCCESS:
                return False
        return not self.delivery.health()["pending"]

    def shutdown(self) -> None:
        self.processor.shutdown()
